# Deployment commands

Contents: preflight; source; access; credentials; OAuth and trust; build; database; web.

Run the commands in Bash in order. Resolve `SKILL_DIR` to the directory containing this skill's SKILL.md. These commands describe a new installation; inspect and preserve an existing installation before applying changes. Do not overwrite another application's namespace, OAuthClient, or Secrets.

## 1. Preflight and source

```bash
set -euo pipefail
NS=modelguard
SOURCE_REVISION=b11b29e33055c5b1755c3c0c5b1eae8b5287e04b
# Commit SHA of the ModelOps overlay that is copied into this upstream tree.
OVERLAY_REVISION=${OVERLAY_REVISION:?Set this to the ModelOps commit containing the overlay}
MG_WORKDIR="$PWD/modelguard-openshift-work"
mkdir -p "$MG_WORKDIR"
oc whoami
oc whoami --show-server
oc get clusterversion version -o jsonpath='{.status.desired.version}{"\n"}'
oc get storageclass
oc auth can-i create oauthclients.oauth.openshift.io
oc get authentication.config.openshift.io cluster -o jsonpath='{.spec.type}{"\n"}'
oc get --raw /.well-known/oauth-authorization-server > "$MG_WORKDIR/oauth-metadata.json"
jq -e '.issuer and (.scopes_supported | index("user:info")) and (.code_challenge_methods_supported | index("S256"))' "$MG_WORKDIR/oauth-metadata.json"
```

Confirm version 4.22.22, an appropriate default StorageClass, a usable integrated image registry, and integrated OAuth metadata. For an absent default StorageClass, add the selected `storageClassName` to the PVC manifest before creating it. Read-only cluster checks can be performed by an administrator when the deployer lacks permission. Do not change the cluster's authentication mode to make this recipe fit.

```bash
git clone https://github.com/TimurRakhmatullin86/modelguard.git "$MG_WORKDIR/source"
git -C "$MG_WORKDIR/source" checkout --detach "$SOURCE_REVISION"
test "$(git -C "$MG_WORKDIR/source" rev-parse HEAD)" = "$SOURCE_REVISION"
git -C "$MG_WORKDIR/source" status --short
cp -R "$SKILL_DIR/assets/overlay/." "$MG_WORKDIR/source/"
```

Review the copied source changes. The overlay replaces `lib/auth.ts` and the sign-in page, fixes model-detail session/owner checks, and adds the OpenShift provider, health routes, token helper, and Docker build files. Preserve the included upstream MIT license. On an upgraded fork, merge these changes instead of blindly copying over local modifications.

## 2. Namespace, Service, Route

Create the namespace only when it does not exist; otherwise verify it is the intended application namespace.

```bash
if [ -z "$(oc get namespace "$NS" --ignore-not-found -o name)" ]; then
  oc new-project "$NS"
fi
oc -n "$NS" auth can-i create buildconfigs.build.openshift.io
oc -n "$NS" auth can-i create routes.route.openshift.io
oc -n "$NS" auth can-i create deployments.apps
oc -n "$NS" apply -f "$SKILL_DIR/assets/openshift/access.yaml"
ROUTE_HOST=$(oc -n "$NS" get route modelguard -o jsonpath='{.spec.host}')
test -n "$ROUTE_HOST"
OAUTH_ISSUER=$(jq -er '.issuer' "$MG_WORKDIR/oauth-metadata.json")
OAUTH_CLIENT_ID="modelguard-${NS}"
printf 'Route: https://%s\nOAuth callback: https://%s/api/auth/callback/openshift\n' "$ROUTE_HOST" "$ROUTE_HOST"
```

The Route can return 503 until the web pod is ready. For a custom host, set it before generating the OAuthClient and NEXTAUTH_URL; configure matching DNS and ingress certificates.

## 3. Credentials

Use private files outside the source/build context. Disable shell tracing. Reuse existing Secrets on reruns; missing expected keys indicate an inconsistent installation to repair, not permission to rotate everything.

```bash
set +x
umask 077
MG_PRIVATE=$(mktemp -d "$MG_WORKDIR/private.XXXXXX")
if [ -z "$(oc -n "$NS" get secret modelguard-database --ignore-not-found -o name)" ]; then
  openssl rand -hex 32 | tr -d '\n' > "$MG_PRIVATE/POSTGRESQL_PASSWORD"
  printf 'postgresql://modelguard:%s@modelguard-postgresql:5432/modelguard?schema=public&connection_limit=5&connect_timeout=5&pool_timeout=5' \
    "$(cat "$MG_PRIVATE/POSTGRESQL_PASSWORD")" > "$MG_PRIVATE/DATABASE_URL"
  oc -n "$NS" create secret generic modelguard-database \
    --from-file=POSTGRESQL_PASSWORD="$MG_PRIVATE/POSTGRESQL_PASSWORD" \
    --from-file=DATABASE_URL="$MG_PRIVATE/DATABASE_URL"
fi
if [ -z "$(oc -n "$NS" get secret modelguard-auth --ignore-not-found -o name)" ]; then
  openssl rand -hex 32 | tr -d '\n' > "$MG_PRIVATE/NEXTAUTH_SECRET"
  openssl rand -hex 32 | tr -d '\n' > "$MG_PRIVATE/OPENSHIFT_OAUTH_CLIENT_SECRET"
  oc -n "$NS" create secret generic modelguard-auth \
    --from-file=NEXTAUTH_SECRET="$MG_PRIVATE/NEXTAUTH_SECRET" \
    --from-file=OPENSHIFT_OAUTH_CLIENT_SECRET="$MG_PRIVATE/OPENSHIFT_OAUTH_CLIENT_SECRET"
fi
oc -n "$NS" get secret modelguard-database -o json | \
  jq -e '.data.POSTGRESQL_PASSWORD and .data.DATABASE_URL' >/dev/null
oc -n "$NS" get secret modelguard-auth -o json | \
  jq -e '.data.NEXTAUTH_SECRET and .data.OPENSHIFT_OAUTH_CLIENT_SECRET' >/dev/null
```

Do not commit, attach, or print private files. Kubernetes Secret content is sensitive even when base64-encoded.

## 4. Register OpenShift OAuth and trust

Use the actual issuer from discovery. Verify its authorization and token endpoints equal `${OAUTH_ISSUER}/oauth/authorize` and `${OAUTH_ISSUER}/oauth/token`; adapt the provider explicitly if the discovered endpoints differ.

```bash
oc -n "$NS" get secret modelguard-auth \
  -o jsonpath='{.data.OPENSHIFT_OAUTH_CLIENT_SECRET}' | base64 -d > "$MG_PRIVATE/OPENSHIFT_OAUTH_CLIENT_SECRET"
printf 'OAUTH_CLIENT_ID=%s\nOAUTH_CLIENT_SECRET=%s\nROUTE_HOST=%s\n' \
  "$OAUTH_CLIENT_ID" "$(cat "$MG_PRIVATE/OPENSHIFT_OAUTH_CLIENT_SECRET")" "$ROUTE_HOST" > "$MG_PRIVATE/oauth.params"
oc process --local -f "$SKILL_DIR/assets/openshift/oauth-client.yaml" \
  --param-file="$MG_PRIVATE/oauth.params" > "$MG_PRIVATE/oauth-client.json"
oc apply --server-side --field-manager=modelguard-deployer --dry-run=server \
  -f "$MG_PRIVATE/oauth-client.json"
oc apply --server-side --field-manager=modelguard-deployer -f "$MG_PRIVATE/oauth-client.json"
```

An administrator with OAuthClient permission must run those last two commands if the deployer cannot. The manifest contains a credential; transfer it privately. Do not grant those permissions to the application. Do not use `--force-conflicts` on an existing OAuthClient owned by another manager without resolving ownership.

Create a trust bundle for the internal API and OAuth ingress. Obtain certificates from cluster configuration, not an unauthenticated TLS connection.

```bash
oc -n "$NS" get configmap kube-root-ca.crt -o jsonpath='{.data.ca\.crt}' > "$MG_WORKDIR/api-ca.crt"
oc -n openshift-config-managed get configmap default-ingress-cert \
  -o jsonpath='{.data.ca-bundle\.crt}' > "$MG_WORKDIR/ingress-ca.crt"
test -s "$MG_WORKDIR/api-ca.crt"
test -s "$MG_WORKDIR/ingress-ca.crt"
cat "$MG_WORKDIR/api-ca.crt" "$MG_WORKDIR/ingress-ca.crt" > "$MG_WORKDIR/ca-bundle.crt"
oc -n "$NS" create configmap modelguard-trust \
  --from-file=ca-bundle.crt="$MG_WORKDIR/ca-bundle.crt" --dry-run=client -o yaml | oc -n "$NS" apply -f -
OPENSHIFT_ALLOWED_USERS=''
oc -n "$NS" create configmap modelguard-config \
  --from-literal=NEXTAUTH_URL="https://${ROUTE_HOST}" \
  --from-literal=OPENSHIFT_OAUTH_ISSUER="$OAUTH_ISSUER" \
  --from-literal=OPENSHIFT_API_URL=https://kubernetes.default.svc \
  --from-literal=OPENSHIFT_OAUTH_CLIENT_ID="$OAUTH_CLIENT_ID" \
  --from-literal=OPENSHIFT_ALLOWED_USERS="$OPENSHIFT_ALLOWED_USERS" \
  --dry-run=client -o yaml | oc -n "$NS" apply -f -
```

For a custom OAuth component hostname/certificate, append its verified root/intermediate CA chain to the bundle before creating the ConfigMap; the default ingress bundle might not cover it. For public CA certificates the Node image also retains its standard trust roots. If your cluster exposes a different internal API service name, update OPENSHIFT_API_URL and trust together. Refresh this ConfigMap and restart web when cluster CAs rotate.

An empty allowlist admits all authenticated cluster users; set comma-separated exact usernames to restrict sign-in. This is not Kubernetes namespace RBAC. Use the existing IdP selected on the OpenShift login page.

## 5. Build and pin the image

Use an available image-registry/push credential path. The default BuildConfig requires OpenShift builds and its integrated registry. If disabled, build `Dockerfile.openshift` with an approved external builder, push to the selected registry, and supply that immutable digest to the later templates.

```bash
IMAGE_TAG="${SOURCE_REVISION:0:12}-$(date -u +%Y%m%d%H%M%S)"
oc process --local -f "$SKILL_DIR/assets/openshift/build.yaml" \
  -p IMAGE_TAG="$IMAGE_TAG" -p SOURCE_REVISION="$SOURCE_REVISION" \
  -p OVERLAY_REVISION="$OVERLAY_REVISION" | oc -n "$NS" apply -f -
oc -n "$NS" start-build modelguard --from-dir="$MG_WORKDIR/source" --follow --wait
IMAGE_REPO=$(oc -n "$NS" get imagestream modelguard -o jsonpath='{.status.dockerImageRepository}')
IMAGE_DIGEST=$(oc -n "$NS" get imagestreamtag "modelguard:${IMAGE_TAG}" -o jsonpath='{.image.metadata.name}')
test -n "$IMAGE_REPO"
[[ "$IMAGE_DIGEST" == sha256:* ]]
IMAGE_REF="${IMAGE_REPO}@${IMAGE_DIGEST}"
printf '%s\n' "$IMAGE_REF" > "$MG_WORKDIR/image-ref.txt"
```

Registry pulls, Debian packages, npm packages, and Prisma engine downloads require build-time egress; mirror these for disconnected deployment. Runtime needs the database, DNS, the internal API, and the OAuth issuer. Pin base image digests in controlled releases. Do not silently replace `npm ci` with `npm install` to mask lockfile failures.

## 6. Database and schema

```bash
oc process --local -f "$SKILL_DIR/assets/openshift/postgresql.yaml" | \
  oc -n "$NS" apply --dry-run=server -f -
oc process --local -f "$SKILL_DIR/assets/openshift/postgresql.yaml" | oc -n "$NS" apply -f -
oc -n "$NS" rollout status deployment/modelguard-postgresql --timeout=600s
oc process --local -f "$SKILL_DIR/assets/openshift/schema-job.yaml" -p IMAGE_REF="$IMAGE_REF" \
  > "$MG_WORKDIR/schema-job.json"
oc -n "$NS" create --dry-run=server -f "$MG_WORKDIR/schema-job.json"
SCHEMA_JOB=$(oc -n "$NS" create -f "$MG_WORKDIR/schema-job.json" -o name)
oc -n "$NS" wait --for=condition=complete "$SCHEMA_JOB" --timeout=600s
oc -n "$NS" logs "$SCHEMA_JOB"
```

This initializes a new database with `db push --skip-generate`. Do not automatically run it over an existing schema upgrade; use backups and reviewed migrations. No Prisma code generation or npm install runs during pod startup.

## 7. Web rollout

```bash
oc process --local -f "$SKILL_DIR/assets/openshift/web.yaml" -p IMAGE_REF="$IMAGE_REF" \
  > "$MG_WORKDIR/web.json"
oc -n "$NS" apply --dry-run=server -f "$MG_WORKDIR/web.json"
oc -n "$NS" apply -f "$MG_WORKDIR/web.json"
oc -n "$NS" rollout status deployment/modelguard --timeout=600s
oc -n "$NS" get pods,services,routes,pvc
```

Delete only the temporary private files created above after successful registration and Secret creation (`rm -rf -- "$MG_PRIVATE"` after verifying its value). Keep the non-secret CA, image-digest record, and rendered deployment files as deployment evidence. Proceed to verification and token issuance; do not call the work complete just because the pod is Ready.
