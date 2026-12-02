#!/usr/bin/env bash
# Install the namespace-local EvalHub and its dedicated PostgreSQL database.
set +x
set -euo pipefail
umask 077
cd -- "$(dirname -- "$0")"
ns=vllm
db=modelops-evalhub-postgres
db_secret=modelops-evalhub-db
manager=modelops-vllm-evalhub
cr=evalhubs.trustyai.opendatahub.io
label_path='go-template={{with index .metadata.labels "app.kubernetes.io/managed-by"}}{{.}}{{end}}'
die() { printf '%s\n' "$*" >&2; exit 1; }
get() { oc -n "$ns" get "$@"; }
exists() {
  local found
  found=$(get "$1" --ignore-not-found -o name) || exit 1
  [[ -n $found ]]
}
require_owner() {
  [[ $(get "$1" -o "$label_path") == "$manager" ]] ||
    die "$ns/$1 already exists with a different owner. Resolve the name collision before installing."
}
wait_for_hub() {
  oc -n "$ns" wait --for=condition=Ready "$cr/evalhub" --timeout=10m
  local providers deadline
  deadline=$((SECONDS + 120))
  while (( SECONDS < deadline )); do
    providers=$(get "$cr/evalhub" -o jsonpath='{.status.activeProviders}')
    if grep -Eq '"garak"' <<< "$providers"; then
      printf '%s\n' 'EvalHub is Ready and Garak is active at https://evalhub.vllm.svc:8443'
      return
    fi
    sleep 2
  done
  die "EvalHub is Ready, but garak did not become active in status.activeProviders in $ns/evalhub within 120 seconds. Current providers: ${providers:-<none>}"
}
[[ $# -eq 0 ]] || die "Usage: $0"
oc get namespace "$ns" -o name >/dev/null
oc get --raw /apis/trustyai.opendatahub.io/v1 >/dev/null
hubs=$(get "$cr" -o jsonpath='{range .items[*]}{.metadata.name}{"\n"}{end}')
[[ -z $hubs || $hubs == evalhub ]] ||
  die "Another EvalHub already exists in $ns. Inspect it before installing a second instance."

if [[ $hubs == evalhub ]]; then
  tenancy=$(get "$cr/evalhub" -o jsonpath='{.spec.tenancy}')
  [[ $tenancy == single ]] || die "The existing $ns/evalhub uses tenancy '$tenancy'. Review its placement before continuing."
  if [[ $(get "$cr/evalhub" -o "$label_path") != "$manager" ]]; then
    printf '%s\n' "Using the existing single-tenant $ns/evalhub and its configured database."
    wait_for_hub
    exit 0
  fi
  current_db_secret=$(get "$cr/evalhub" -o jsonpath='{.spec.database.secret}')
  [[ $current_db_secret == "$db_secret" ]] || die "$ns/evalhub uses a different database Secret."
else
  for workload in deployment/evalhub service/evalhub; do
    if exists "$workload"; then
      # A concurrent installer can already have created the CR and its children.
      exists "$cr/evalhub" || die "$ns/$workload exists without its EvalHub CR. Inspect it before installing."
      require_owner "$cr/evalhub"
    fi
  done
fi

for resource in "pvc/$db" "service/$db" "deployment/$db" "secret/$db_secret"; do
  if exists "$resource"; then require_owner "$resource"; fi
done
tmpdir=$(mktemp -d)
trap 'rm -rf -- "$tmpdir"' EXIT

if ! exists "secret/$db_secret"; then
  if exists "pvc/$db" || exists "deployment/$db"; then
    exists "secret/$db_secret" || die "PostgreSQL storage or workload exists without its original Secret. Restore $db_secret from backup."
  else
    openssl rand -hex 32 | tr -d '\n' > "$tmpdir/password"
    {
      printf 'postgres://evalhub:'
      cat "$tmpdir/password"
      printf '@%s.%s.svc:5432/evalhub' "$db" "$ns"
    } > "$tmpdir/db-url"
    # Atomic create. Another installer may finish first and supply the shared password.
    if ! oc -n "$ns" create secret generic "$db_secret" --from-file="postgresql-password=$tmpdir/password" \
        --from-file="db-url=$tmpdir/db-url" --dry-run=client -o yaml |
        oc label --local -f - "app.kubernetes.io/managed-by=$manager" -o yaml |
        oc -n "$ns" create -f - >/dev/null; then
      exists "secret/$db_secret" || die "Could not create database credentials."
    fi
  fi
fi
require_owner "secret/$db_secret"
# Check the two keys agree without printing either value or passing it to a subprocess.
valid=$(get "secret/$db_secret" -o 'go-template={{with index .data "postgresql-password"}}{{$password := base64decode .}}{{with index $.data "db-url"}}{{if eq (base64decode .) (printf "postgres://evalhub:%s@modelops-evalhub-postgres.vllm.svc:5432/evalhub" $password)}}ok{{end}}{{end}}{{end}}')
[[ $valid == ok ]] || die "The existing database Secret is incomplete or its DSN does not match the project database. Check both keys."

# Use create-only for each object so a concurrent install cannot adopt another owner's resource.
# The manifest orders the PVC ahead of the Deployment for first-time database initialization.
awk -v dir="$tmpdir" 'BEGIN{n=1} /^---[[:space:]]*$/{n++;next} {print > (dir "/postgres-" n ".yaml")}' postgres.yaml
ensure_created() {
  local resource=$1 manifest=$2
  if ! exists "$resource"; then
    if ! oc -n "$ns" create -f "$manifest"; then
      exists "$resource" || die "Failed to create $ns/$resource."
    fi
  fi
  require_owner "$resource"
}
ensure_created "pvc/$db" "$tmpdir/postgres-1.yaml"
ensure_created "service/$db" "$tmpdir/postgres-2.yaml"
ensure_created "deployment/$db" "$tmpdir/postgres-3.yaml"
oc -n "$ns" rollout status "deployment/$db" --timeout=10m
ensure_created "$cr/evalhub" evalhub.yaml
wait_for_hub
