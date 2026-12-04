# Verification, API token, and operations

Contents: health; login; token issuance; scan/upload; owner isolation; operations; troubleshooting.

Use variables from [deployment commands](deploy.md). Use a real cluster user who can sign in via the configured OpenShift IdP. Certificate-only administrative kubeconfig identities are not necessarily OAuth-login users.

## 1. Health and unauthenticated access

```bash
APP_URL="https://${ROUTE_HOST}"
SERVICE_URL="http://modelguard.${NS}.svc.cluster.local"
curl --fail-with-body --cacert "$MG_WORKDIR/ca-bundle.crt" "$APP_URL/api/healthz"
curl --fail-with-body --cacert "$MG_WORKDIR/ca-bundle.crt" "$APP_URL/api/readyz"
curl -sS --cacert "$MG_WORKDIR/ca-bundle.crt" -D - -o /dev/null "$APP_URL/"
curl -sS --cacert "$MG_WORKDIR/ca-bundle.crt" -o /dev/null -w '%{http_code}\n' "$APP_URL/api/projects"
curl --fail-with-body --cacert "$MG_WORKDIR/ca-bundle.crt" "$APP_URL/api/auth/providers" | jq -e 'has("openshift") and (has("github") | not)'
oc -n "$NS" exec deployment/modelguard -- node -e \
  'fetch("http://modelguard/api/readyz").then(async r=>{console.log(r.status,await r.text());process.exit(r.ok?0:1)})'
oc -n "$NS" get pods -l app.kubernetes.io/name=modelguard \
  -o custom-columns=NAME:.metadata.name,SCC:.metadata.annotations.openshift\\.io/scc,UID:.spec.containers[0].securityContext.runAsUser
```

Expect health/readiness 200, root redirect to `/auth/signin`, and anonymous API 401. Also test `GET /api/api-keys` without cookies (401) and with a forged `X-Forwarded-User` header (still 401). The health endpoints expose status only. Readiness deliberately fails if the DB/schema is unavailable; do not solve this by switching to a login-page probe.

## 2. Complete real OpenShift login

Open `APP_URL`, click **Sign in with OpenShift**, and authenticate through the cluster's normal identity provider. Approve the first-use identity-only consent. Confirm return to the Route's `/api/auth/callback/openshift`, dashboard access, and Settings access. Inspect logs for OAuth errors without displaying tokens or raw cookies.

Check that the OAuth request uses the intended client ID, exact callback, `scope=user:info`, state, and `code_challenge_method=S256`. After login, `/api/auth/session` should contain the application user ID/name and no OAuth access token. Log out and verify the dashboard again requires a session. Cluster SSO may still allow a subsequent sign-in without entering credentials.

## 3. Create and provide a real API token

Initialize a private token directory for either issuance method:

```bash
umask 077
MG_TOKEN_DIR=$(mktemp -d "$MG_WORKDIR/token.XXXXXX")
```

Use **Settings > API Keys > Create Key** after OpenShift login. Name the key for the intended consumer. The displayed `mg_...` value is the API token; copy it once to the user's secret store. This is a ModelGuard key, not an OpenShift bearer token or the OAuthClient secret. It authorizes the owner's ModelGuard data and does not grant Kubernetes permissions.

When the user requests automated token delivery and the operator has approved exec/Secret access, the included administrative helper can create a key for an **existing signed-in owner**. It refuses to create a missing owner or reuse a duplicate key name. Identify the intended owner's OpenShift User UID; do not assume the deployment operator is that owner.

```bash
# Set the exact OpenShift username of the intended API-key owner.
TOKEN_OWNER='replace-with-real-openshift-username'
OWNER_UID=$(oc get user "$TOKEN_OWNER" -o jsonpath='{.metadata.uid}')
test -n "$OWNER_UID"
TOKEN_NAME="api-$(date -u +%Y%m%d%H%M%S)"
oc -n "$NS" exec deployment/modelguard -- \
  node ops/create-api-key.cjs "$OWNER_UID" "$TOKEN_NAME" > "$MG_TOKEN_DIR/token"
test -s "$MG_TOKEN_DIR/token"
TOKEN_SECRET="modelguard-${TOKEN_NAME}"
oc -n "$NS" create secret generic "$TOKEN_SECRET" --from-file=token="$MG_TOKEN_DIR/token"
```

If the caller cannot read User objects, the owner can supply their own UID with `oc get --raw /apis/user.openshift.io/v1/users/~ | jq -r .metadata.uid`; match it to the requested username. No token exists until the deployment and DB action succeed. Never supply a made-up token or an example as a live credential.

Provide the user the Secret name plus this retrieval command (substitute its actual name):

```bash
oc -n "$NS" get secret "$TOKEN_SECRET" -o jsonpath='{.data.token}' | base64 -d
```

If the user explicitly asks to see the token, disclose only this newly issued application key once through the authorized private response; never expose the OAuth client secret or database credentials. Do not include credentials in the skill, build context, saved report, screenshots, or command logs. Delete the temporary token file after verification and secure handoff. Upstream keys do not expire automatically; coordinate rotation and revocation for automation.

## 4. Scan and upload over Route

Build/use the pinned CLI from the same source, not an unrelated public npm package named `modelguard`.

```bash
cd "$MG_WORKDIR/source"
npm ci --no-audit --no-fund
npm run build:shared
npm run build:cli
mkdir -p "$MG_WORKDIR/demo-project"
printf 'from transformers import AutoModel\nmodel = AutoModel.from_pretrained("meta-llama/Llama-3.1-8B")\n' > "$MG_WORKDIR/demo-project/model.py"
SCAN_EXIT=0
node packages/cli/dist/index.js scan "$MG_WORKDIR/demo-project" \
  --use-case commercial --mau 500000 --format json --quiet \
  > "$MG_WORKDIR/scan.json" || SCAN_EXIT=$?
test "$SCAN_EXIT" -le 1
jq -e '.models | length > 0' "$MG_WORKDIR/scan.json"
jq -e '.directory and .config and .summary and (.issues | type == "array")' "$MG_WORKDIR/scan.json"
```

Exit 0 means no configured failure threshold was met, 1 means compliance findings were emitted, and 2 means a CLI/configuration error. Upload valid results even when the scan returns 1; preserve that exit code as a separate CI gate. Do not use a `scan | curl` pipeline that masks the scanner outcome.

For a UI-created token, place its value in a private file at `$MG_TOKEN_DIR/token` without echoing it to logs. The token directory was initialized in step 3. For the administrative helper, that file already exists. To enter a UI-created token in an interactive Bash shell:

```bash
read -rsp 'Paste the ModelGuard API token: ' MG_INPUT_TOKEN
printf '%s' "$MG_INPUT_TOKEN" > "$MG_TOKEN_DIR/token"
unset MG_INPUT_TOKEN
```

Skip that input step when the helper created the file. Use a private header file to keep the token out of curl's process arguments.

```bash
printf 'Authorization: Bearer %s\n' "$(cat "$MG_TOKEN_DIR/token")" > "$MG_TOKEN_DIR/authorization.header"
HTTP_CODE=$(curl -sS --cacert "$MG_WORKDIR/ca-bundle.crt" \
  -H @"$MG_TOKEN_DIR/authorization.header" -H 'Content-Type: application/json' \
  --data-binary @"$MG_WORKDIR/scan.json" -o "$MG_WORKDIR/upload.json" -w '%{http_code}' \
  "$APP_URL/api/scan")
test "$HTTP_CODE" = 201
PROJECT_ID=$(jq -er .projectId "$MG_WORKDIR/upload.json")
curl --fail-with-body --cacert "$MG_WORKDIR/ca-bundle.crt" \
  -H @"$MG_TOKEN_DIR/authorization.header" "$APP_URL/api/projects" | jq .
curl --fail-with-body --cacert "$MG_WORKDIR/ca-bundle.crt" \
  -H @"$MG_TOKEN_DIR/authorization.header" "$APP_URL/api/projects/$PROJECT_ID/issues" | jq .
```

Refresh the signed-in owner's dashboard and verify project, model, and issue details. The dashboard does not scan an arbitrary remote directory itself; CI/CLI sends the result.

## 5. Test the internal Service with the same token

The following process runs inside the web pod, reaches the Service DNS, and receives the token and scan via standard input. It does not embed the token in process arguments. It intentionally uploads a second scan of the same demo project.

```bash
jq -n --rawfile token "$MG_TOKEN_DIR/token" --slurpfile scan "$MG_WORKDIR/scan.json" \
  '{token: $token, scan: $scan[0]}' | \
oc -n "$NS" exec -i deployment/modelguard -- node -e '
let input="";
process.stdin.on("data", chunk => input += chunk);
process.stdin.on("end", async () => {
  try {
    const {token, scan}=JSON.parse(input);
    const headers={Authorization:`Bearer ${token.trim()}`,"Content-Type":"application/json"};
    const upload=await fetch("http://modelguard/api/scan",{method:"POST",headers,body:JSON.stringify(scan)});
    if(upload.status!==201) throw new Error(`Upload HTTP ${upload.status}`);
    const projects=await fetch("http://modelguard/api/projects",{headers});
    if(!projects.ok) throw new Error(`Projects HTTP ${projects.status}`);
    console.log("Service upload: 201; projects:",await projects.json());
  } catch(error) { console.error(error.message); process.exitCode=1; }
});'
```

For other pods, use `http://modelguard.${NS}.svc.cluster.local` and the same bearer header. Existing namespace-wide NetworkPolicies may require an allow rule for those clients. Prefer a Secret volume or secretKeyRef for the client; do not bake tokens into images.

## 6. Verify isolation

Sign in as a second real cluster user and create a second key. With that key, the first user's project must be absent from `GET /api/projects`, and `GET /api/projects/<first-user-project>/issues` must return 404. With no key or an invalid key, APIs return 401. Browser project-detail URLs must also enforce ownership. If an allowlist is configured, test one excluded username and require sign-in denial.

## 7. Operations

Back up before changing the schema:

```bash
umask 077
oc -n "$NS" exec deployment/modelguard-postgresql -- \
  sh -c 'PGPASSWORD="$POSTGRESQL_PASSWORD" pg_dump -h 127.0.0.1 -U modelguard -d modelguard -Fc' \
  > "$MG_WORKDIR/modelguard-backup.dump"
test -s "$MG_WORKDIR/modelguard-backup.dump"
```

Backups contain keys and OAuth account data; retain them in the user's approved secret-aware backup destination. Test restores in an isolated database. Application rollback (`oc rollout undo deployment/modelguard`) does not roll back schema changes. Retain the old digest, schema plan, and backup; never reset the DB to make an old image start.

Update ConfigMaps/Secrets then `oc -n "$NS" rollout restart deployment/modelguard`. Recreate the CA bundle after CA changes. Rotate the database password and DATABASE_URL together and restart PostgreSQL/web in a planned window. Rotate OAuthClient and app client secret together. Rotate NEXTAUTH_SECRET only intentionally because sessions are invalidated.

Revoke a ModelGuard key by deleting its ApiKey row using a narrowly scoped owner/key-ID administrative operation; deleting the Kubernetes Secret alone does not revoke the DB key. The inspected application has no revocation UI. Never broadly delete another user's keys. For shutdown, scale web and DB to zero and remove the Route/OAuthClient if requested; retain PVC and Secrets. Delete PVC/namespace only when data deletion is explicitly requested.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| Build fails | Root manifests/lockfile, npm and Prisma egress, build memory, Node/OpenSSL platform; no npm-install fallback |
| ImagePullBackOff | Registry credentials, immutable image reference, RHEL image pull entitlement |
| PVC Pending | StorageClass, capacity/topology; WaitForFirstConsumer is resolved by scheduling the DB pod |
| SCC rejects a pod | Remove fixed UID/GID; inspect volume permissions and admitted policy, not anyuid |
| Schema Job fails | DB rollout, DATABASE_URL, NetworkPolicy, Prisma engine; inspect logs, do not force-reset |
| Readiness 503 | DB connectivity, required config/Secret keys, User table initialized |
| Route 503 | Admitted Route, Service http port, selectors, ready endpoints |
| OAuth invalid client/redirect | Client ID/secret equality, HTTPS NEXTAUTH_URL, exact callback, stale rollout |
| OAuth TLS errors | Correct API and OAuth CA chains; never disable TLS verification |
| Login succeeds but data absent | Correct OpenShift UID/provider account; GitHub and OpenShift accounts are distinct |
| API 401 | ModelGuard key required, not `oc whoami -t`; ensure no trailing newline in bearer value |
| Token helper rejects owner | Complete that owner's first browser login and confirm metadata.uid |
| Callback fails only through Route | HTTPS canonical URL, cookies, state/PKCE, issuer reachability, router forwarding |

Record real cluster checks separately from local build/mock checks. Do not claim a live Route, working OAuth login, or issued token until each has been observed.
