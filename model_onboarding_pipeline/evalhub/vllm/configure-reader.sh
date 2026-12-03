#!/usr/bin/env bash
# Configure or refresh the Secret consumed by the existing Tekton report task.
set +x
set -euo pipefail
umask 077
here=$(cd -- "$(dirname -- "$0")" && pwd)
namespace=vllm
client_namespace=modelops-evalhub-clients
account=modelops-garak-evalhub-reader
ca_configmap=modelops-garak-evalhub-service-ca
poll_timeout=${POLL_TIMEOUT_SECONDS:-18000}
: "${EVALUATION_OWNER:?Set EVALUATION_OWNER to the EvalHub job resource.owner of the evaluation producer.}"
: "${READER_AUTO_REFRESH:=true}"
case "$READER_AUTO_REFRESH" in
    true) ttl_margin=1200 ;;
    false) ttl_margin=120 ;;
    *) echo 'READER_AUTO_REFRESH must be true or false.' >&2; exit 1 ;;
esac
command -v oc >/dev/null
command -v python3 >/dev/null
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT
trap 'exit 1' HUP INT TERM

discovery_timeout=$(python3 - "$EVALUATION_OWNER" "$poll_timeout" "${DISCOVERY_TIMEOUT_SECONDS:-}" <<'PY'
import re
import sys
owner, seconds, discovery = sys.argv[1:]
if not re.fullmatch(r'[!-~]+', owner):
    sys.exit('EVALUATION_OWNER must contain visible ASCII characters without spaces.')
if not re.fullmatch(r'[1-9][0-9]{0,4}', seconds) or not 1 <= int(seconds) <= 18000:
    sys.exit('POLL_TIMEOUT_SECONDS must be an integer in 1..18000.')
if discovery and (not re.fullmatch(r'[0-9]{1,3}', discovery) or int(discovery) > 300):
    sys.exit('DISCOVERY_TIMEOUT_SECONDS must be an integer in 0..300.')
print(min(int(seconds), int(discovery) if discovery else 90))
PY
)
oc get namespace "$namespace" >/dev/null
client_project=$(oc get namespace "$client_namespace" --ignore-not-found -o name)
if [[ -z $client_project ]]; then
    oc create namespace "$client_namespace" || oc get namespace "$client_namespace" >/dev/null
fi
oc apply -f "$here/reader-rbac.yaml"
oc apply -f "$here/reader-ca.yaml"

# The service-ca controller writes this key asynchronously. A fresh token is
# requested only after its public trust bundle has arrived.
for ((attempt=0; attempt<60; attempt++)); do
    oc -n "$namespace" get configmap "$ca_configmap" \
        -o 'go-template={{with .data}}{{with index . "service-ca.crt"}}{{.}}{{end}}{{end}}' > "$work/ca.crt"
    [[ -s $work/ca.crt ]] && break
    sleep 2
done
if [[ ! -s $work/ca.crt ]]; then
    echo "No service-ca.crt was injected into ConfigMap $namespace/$ca_configmap within 120 seconds." >&2
    exit 1
fi
python3 - "$work/ca.crt" <<'PY'
import ssl
import sys
ssl.create_default_context(cafile=sys.argv[1])
PY

# Keep the two-hour request for short polls and allow time for renewal on longer polls.
token_seconds=$((poll_timeout + 3600))
if (( token_seconds < 7200 )); then token_seconds=7200; fi
oc -n "$client_namespace" create token "$account" --duration="${TOKEN_DURATION:-${token_seconds}s}" > "$work/issued"
python3 - "$work" "$client_namespace" "$account" "$poll_timeout" "$ttl_margin" <<'PY'
import base64
import datetime
import json
import sys
import time
from pathlib import Path

work, namespace, account, poll, margin = sys.argv[1:]
path = Path(work)
try:
    token = (path / 'issued').read_text().strip()
    _, payload, _ = token.split('.')
    claims = json.loads(base64.urlsafe_b64decode(payload + '=' * (-len(payload) % 4)))
    exp = claims['exp']
    if type(exp) is not int or claims.get('sub') != f'system:serviceaccount:{namespace}:{account}':
        raise ValueError
    expiry = datetime.datetime.fromtimestamp(exp, datetime.timezone.utc)
except (ValueError, KeyError, TypeError, OverflowError, OSError):
    sys.exit('Unexpected service-account token subject or expiration. Check TokenRequest support.')
if exp - time.time() < int(poll) + int(margin):
    sys.exit(f'Issued token expires before the polling window plus {int(margin)//60} minutes. Check the cluster token cap or reduce POLL_TIMEOUT_SECONDS.')
(path / 'token').write_text(token)  # Secret env values cannot contain a newline.
(path / 'expiry').write_text(expiry.isoformat(timespec='seconds'))
PY

# Use only cluster metadata from the current kubeconfig. A private, temporary
# kubeconfig reads the new token from a file, so its bearer never enters argv.
oc config view --flatten --minify --raw -o 'jsonpath={.clusters[0].cluster}' > "$work/cluster.json"
python3 - "$work" <<'PY'
import json
import sys
from pathlib import Path
p = Path(sys.argv[1]).resolve()
cluster = json.loads((p / 'cluster.json').read_text())
config = {'apiVersion': 'v1', 'kind': 'Config',
          'clusters': [{'name': 'target', 'cluster': cluster}],
          'users': [{'name': 'reader', 'user': {'tokenFile': str(p / 'token')}}],
          'contexts': [{'name': 'reader', 'context': {'cluster': 'target', 'user': 'reader'}}],
          'current-context': 'reader'}
(p / 'reader.kubeconfig').write_text(json.dumps(config))
PY
# Use the actual bearer to measure effective access, including other bindings.
check_access() {
    local verb=$1 resource=$2 expected=$3
    printf '{"apiVersion":"authorization.k8s.io/v1","kind":"SelfSubjectAccessReview","spec":{"resourceAttributes":{"namespace":"vllm","group":"trustyai.opendatahub.io","resource":"%s","verb":"%s"}}}' \
        "$resource" "$verb" > "$work/review.json"
    oc --request-timeout=15s --kubeconfig="$work/reader.kubeconfig" create --raw=/apis/authorization.k8s.io/v1/selfsubjectaccessreviews \
        -f "$work/review.json" > "$work/result.json"
    python3 - "$work/result.json" "$expected" "$verb" "$resource" <<'PY'
import json
import sys
path, expected, verb, resource = sys.argv[1:]
with open(path) as stream:
    status = json.load(stream)['status']
if status.get('evaluationError') or status.get('allowed') is not (expected == 'allow'):
    sys.exit(f'Unexpected effective RBAC for {verb} {resource} in vllm (expected {expected}). Inspect RoleBindings and ClusterRoleBindings.')
PY
}
for resource in evaluations providers; do
    check_access get "$resource" allow
    check_access list "$resource" allow
    for verb in create update patch delete deletecollection; do
        check_access "$verb" "$resource" deny
    done
done

# Exercise the exact, namespace-local Kubernetes rights used to archive provider pod logs.
for pair in "list jobs.batch" "list pods" "get pods --subresource=log"; do
    read -r -a check_args <<< "$pair"
    oc --request-timeout=15s --kubeconfig="$work/reader.kubeconfig" auth can-i "${check_args[@]}" -n "$namespace" --quiet || {
        echo "The reader lacks $pair in $namespace. Inspect the reader Role and RoleBinding." >&2
        exit 1
    }
done

# Client-side apply would persist a copy of credential data in an annotation.
# Create or merge the reader keys; other Secret keys are left in place.
secret_args=("--from-literal=url=https://evalhub.vllm.svc:8443" "--from-literal=tenant=$namespace"
             "--from-literal=owner=$EVALUATION_OWNER" "--from-literal=pollTimeoutSeconds=$poll_timeout"
             "--from-literal=discoveryTimeoutSeconds=$discovery_timeout"
             "--from-file=token=$work/token" "--from-file=ca.crt=$work/ca.crt")
oc -n "$namespace" create secret generic "$account" "${secret_args[@]}" --dry-run=client -o json > "$work/desired.json"
published=false
for attempt in 1 2 3; do
    revision=$(oc -n "$namespace" get secret "$account" --ignore-not-found -o 'jsonpath={.metadata.resourceVersion}')
    if [[ -z $revision ]]; then
        if oc -n "$namespace" create -f "$work/desired.json" 2> "$work/secret-error"; then published=true; break; fi
    else
        python3 - "$work" "$revision" <<'PY'
import json
import sys
from pathlib import Path
p = Path(sys.argv[1])
data = json.loads((p / 'desired.json').read_text())['data']
(p / 'patch.json').write_text(json.dumps({'metadata': {'resourceVersion': sys.argv[2]}, 'data': data}))
PY
        if oc -n "$namespace" patch secret "$account" --type=merge --patch-file="$work/patch.json" \
                 --field-manager=modelops-evalhub-reader 2> "$work/secret-error"; then published=true; break; fi
    fi
    sleep 1
done
if [[ $published != true ]]; then
    echo "Could not update Secret $namespace/$account. Check create/patch permissions, immutability and concurrent changes." >&2
    exit 1
fi
printf 'Initial reader token expires %s.\n' "$(cat "$work/expiry")"
if [[ $READER_AUTO_REFRESH == true ]]; then
    oc apply -f "$here/refresh-reader.yaml"
    oc -n "$client_namespace" patch cronjob modelops-evalhub-reader-refresh --type=merge -p '{"spec":{"suspend":false}}'
    echo 'Reader refresh is scheduled every 10 minutes in modelops-evalhub-clients.'
else
    echo 'Automatic refresh setup skipped. If a previous refresh CronJob exists, suspend it separately.'
fi
