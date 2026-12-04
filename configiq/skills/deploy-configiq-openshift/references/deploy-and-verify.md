# Deploy and verify

Contents: prerequisites; prepare files; render and deploy; admission and connectivity; functional requests; Route; evidence.

## 1. Inspect prerequisites

Use Bash with `set -euo pipefail`. Require `oc` from the 4.22.22 client download, `jq`, and `curl`. Local Node.js and Python are not deployment prerequisites. Obtain `oc` from the console's Command line tools page or [the official 4.22.22 client directory](https://mirror.openshift.com/pub/openshift-v4/clients/ocp/4.22.22/).

```bash
oc whoami
oc config current-context
oc whoami --show-server
oc version
oc get clusterversion version -o jsonpath='{.status.desired.version}{"\n"}'
oc get nodes -l kubernetes.io/arch=amd64 -o wide
oc get storageclass
oc get namespace openshift-ingress --show-labels
```

Verify server version `4.22.22` and check upgrade conditions. Do not upgrade the cluster. If inventory is forbidden, obtain the administrator's output; namespace deployment does not itself require cluster-admin. Check rights to Deployments, Services, ConfigMaps, PVCs, ServiceAccounts, NetworkPolicies, Routes, Pod logs, exec, and port-forward. No workload needs a cluster role or service-account token.

Select the existing default StorageClass only when exactly one is identified; otherwise use the user's selected class. Require RWO storage and adequate quota. Inspect an existing namespace before applying fixed resource names, avoiding unrelated resources.

Image pulls require GHCR and Docker Hub, including registry redirects. Pricing collectors need outbound HTTPS to their enabled providers. AISim and the webapp may fetch Hugging Face model configs or benchmark data. Inspect egress rules and proxy/CA needs. Baked simulator data does not make all application features offline.

## 2. Prepare files

Resolve `SKILL_DIR` to this installed skill's actual directory. Edit copies in the deployment work directory.

```bash
export NS=configiq
export DEPLOY_DIR="$PWD/configiq-openshift"
mkdir -p "$DEPLOY_DIR"
cp -R "$SKILL_DIR/assets/." "$DEPLOY_DIR/"
cd "$DEPLOY_DIR"
```

Use an authorized existing project. If absent and creation is permitted:

```bash
oc new-project "$NS"
```

Set a real discovered StorageClass, not the literal placeholder:

```bash
export STORAGE_CLASS='<existing-storageclass>'
oc get storageclass "$STORAGE_CLASS"
oc -n "$NS" get resourcequota,limitrange
oc -n "$NS" get deployment,service,pvc,route,networkpolicy
```

Audit default image digests against `references/image-pins.json`. To update from the reviewed snapshot, verify all application images against one successful upstream build and change the image parameters together.

## 3. Render and deploy core resources

```bash
oc process --local -f configiq-core.yaml \
  -p STORAGE_CLASS="$STORAGE_CLASS" -p VALKEY_STORAGE=5Gi \
  -o yaml > core.rendered.yaml
oc -n "$NS" apply --dry-run=server -f core.rendered.yaml
oc -n "$NS" apply -f core.rendered.yaml

oc -n "$NS" rollout status deployment/configiq-valkey --timeout=15m
oc -n "$NS" get pvc configiq-valkey
oc -n "$NS" rollout status deployment/aisimulators --timeout=20m
oc -n "$NS" rollout status deployment/aicostings --timeout=20m
oc -n "$NS" rollout status deployment/configiq-web --timeout=15m
oc -n "$NS" get pods,service,pvc -l app.kubernetes.io/part-of=configiq -o wide
```

Template processing is local; server dry-run needs a connected cluster. A Deployment dry-run does not prove its Pods will pass SCC admission. Inspect actual Pod/ReplicaSet events. Create the consumer before waiting for a `WaitForFirstConsumer` PVC.

Preserve internal URLs without `/api` suffixes:

```text
AISIMULATORS_GATEWAY_URL=http://aisimulators:7860
AICOSTINGS_GATEWAY_URL=http://aicostings:8080
VALKEY_URL=valkey://configiq-valkey:6379/0
```

Valkey has no password in this isolated namespace baseline; NetworkPolicy permits only AICostings. Trust namespace workload-creation rights accordingly. If authentication is required, configure server and client together using a Secret. Never expose Valkey with a Route or NodePort.

## 4. Verify admission and internal connectivity

```bash
oc -n "$NS" get pods -l app.kubernetes.io/part-of=configiq \
  -o custom-columns='NAME:.metadata.name,SCC:.metadata.annotations.openshift\.io/scc,HOST-USERS:.spec.hostUsers,UID:.spec.containers[0].securityContext.runAsUser,READY:.status.containerStatuses[0].ready,IMAGE-ID:.status.containerStatuses[0].imageID'
oc -n "$NS" exec deployment/configiq-web -- id
oc -n "$NS" exec deployment/aisimulators -- id
oc -n "$NS" exec deployment/aicostings -- id
oc -n "$NS" exec deployment/configiq-valkey -- id
oc -n "$NS" exec deployment/configiq-valkey -- valkey-cli ping
oc -n "$NS" exec deployment/configiq-valkey -- sh -ec 'test -w /data'
```

Expect nonzero UIDs, `PONG`, writable `/data`, and an applicable restricted SCC. `restricted-v3` uses `hostUsers: false`. Leave UID, GID, fsGroup, and SELinux assignment to OpenShift. For a permission error, inspect the path, CSI driver, and admitted group before considering any policy change.

From the web Pod, use its installed Node runtime to check service DNS and HTTP:

```bash
oc -n "$NS" exec deployment/configiq-web -- node -e '
Promise.all([
  ["simulator", "http://aisimulators:7860/simulators"],
  ["pricing", "http://aicostings:8080/health"]
].map(async ([name,url]) => {
  const r=await fetch(url,{signal:AbortSignal.timeout(15000)});
  if(!r.ok) throw new Error(name+": HTTP "+r.status);
  console.log(name, JSON.stringify(await r.json()));
})).catch(e=>{console.error(e.message);process.exit(1)});
'
```

Compare imageID with the recorded image index or corresponding amd64 child digest. CRI-O may report the child digest instead of the requested index.

## 5. Verify API behavior through localhost

Start in a separate terminal; leave running during checks:

```bash
oc -n "$NS" port-forward --address=127.0.0.1 service/configiq-web 3000:3000
```

In the deployment directory:

```bash
export BASE=http://127.0.0.1:3000
mkdir -p evidence
curl --fail-with-body -sS "$BASE/api/version" -o evidence/version.json
jq -e '.version and .gitCommit' evidence/version.json
curl --fail-with-body -sS "$BASE/api/health" -o evidence/health.json
jq -e '.status == "healthy"' evidence/health.json
curl --fail-with-body -sS --max-time 100 "$BASE/api/catalog" -o evidence/catalog.json
jq -e '.simulators | any(.default == true and .available == true and (.systems | length) > 0 and (.models | length) > 0)' evidence/catalog.json
```

Compare the returned `gitCommit` with the expected prefix (`f700db1...` for this snapshot). Review both `aisim` and `blis` entries: a 200 catalog response can still contain an unavailable non-default simulator.

Fixtures use `Qwen/Qwen3-32B`, `h200_sxm`, and `vllm`. Check these against the selected simulator's catalog. When updating images, choose a supported small dense model/system pair and edit all fixtures consistently if needed. Do not pick an arbitrary first model. Omit backend version during discovery and record the returned version.

```bash
curl --fail-with-body -sS --max-time 110 \
  -H 'Content-Type: application/json' --data-binary @predict.json \
  "$BASE/api/predict?include=config,memory,engine" -o evidence/predict.json
jq -e '.simulator == "aisim" and (.ttft | type == "number") and (.tpot | type == "number") and .ttft >= 0 and .tpot >= 0' evidence/predict.json

curl --fail-with-body -sS --max-time 110 \
  -H 'Content-Type: application/json' --data-binary @memory.json \
  "$BASE/api/memory" -o evidence/memory.json
jq -e '.status == "completed" and .metadata.simulator == "aisim" and .gpuCapacity.totalBytes > 0 and .memoryBreakdown.weightsBytes > 0' evidence/memory.json

curl --fail-with-body -sS --max-time 110 \
  -H 'Content-Type: application/json' -H 'Accept: application/json' \
  --data-binary @recommend.json \
  "$BASE/api/recommend" -o evidence/recommend.json
jq -e '.status == "completed" and .simulator == "aisim" and .recommendation.gpusNeeded > 0' evidence/recommend.json
```

The minimum-GPU fixture specifies one concurrent request plus explicit TTFT/TPOT targets. Exactly one of target_concurrency or target_request_rate is required by this frontend schema. Inspect warnings, recommendation topology, and SLA satisfaction. A successful response without a feasible configuration is not a passing recommendation. Adapt checks only after inspecting the new source contract, never just to hide a failure.

Repeat Predict for BLIS after checking its supported pair/backend:

```bash
jq '.simulator = "blis"' predict.json > predict-blis.json
curl --fail-with-body -sS --max-time 110 \
  -H 'Content-Type: application/json' --data-binary @predict-blis.json \
  "$BASE/api/predict?include=memory" -o evidence/predict-blis.json
jq -e '.simulator == "blis" and (.ttft | type == "number") and (.tpot | type == "number")' evidence/predict-blis.json
```

Record unsupported as unsupported; do not substitute AISim. Diagnose binary/catalog mismatch when BLIS cannot answer its advertised supported pairs.

Check pricing independently:

```bash
curl --fail-with-body -sS "$BASE/api/costings/health" -o evidence/pricing-health.json
curl --fail-with-body -sS "$BASE/api/costings/models" -o evidence/pricing-models.json
curl --fail-with-body -sS "$BASE/api/costings/systems" -o evidence/pricing-systems.json
curl --fail-with-body -sS "$BASE/api/costings/offers" -o evidence/pricing-offers.json
jq -e '.status == "ok"' evidence/pricing-health.json
jq '.sources | to_entries[] | select(.value.stale == true or .value.last_error != null)' evidence/pricing-health.json
jq -e '.schema_version == 1 and (.rented | type == "array") and (.purchased | type == "array")' evidence/pricing-offers.json
```

Inspect actual response counts, timestamps, and provider errors. Curated hardware data loads first; large public pricing collections can take minutes. Empty/stale providers must be reported even when health returns `ok`. Key-gated providers with no configured key are optional.

## 6. Verify the HTTPS Route

The supplied Route uses the default cluster ingress and certificate. Use an existing required internal ingress or access-control solution when the deployment must be private. HTTPS does not add application login.

```bash
oc -n "$NS" apply --dry-run=server -f route.yaml
oc -n "$NS" apply -f route.yaml
oc -n "$NS" get route configiq -o yaml
export ROUTE_HOST="$(oc -n "$NS" get route configiq -o jsonpath='{.spec.host}')"
export BASE="https://$ROUTE_HOST"
curl --fail-with-body -sS "$BASE/api/version"
curl --fail-with-body -sS "$BASE/api/health" | jq -e '.status == "healthy"'
curl --fail-with-body -sS --max-time 110 \
  -H 'Content-Type: application/json' --data-binary @predict.json \
  "$BASE/api/predict" | jq -e '.simulator == "aisim" and (.ttft | type == "number")'
```

Require `Admitted=True`. For a private CA, use `curl --cacert <approved-ca-file>` and configure browser trust; do not disable TLS verification as the normal solution. For router-to-Service failures, inspect namespace ingress labels and endpoint mode before adapting NetworkPolicy to actual router traffic.

Open `/`, `/predict`, `/recommend`, `/kv-cache`, `/gpu-explorer`, and pricing pages. Check model selection, prediction, memory breakdown, and recommendation. These estimates model hypothetical GPU deployments, not the worker CPU/GPU hosting ConfigIQ.

## 7. Preserve evidence

```bash
oc -n "$NS" get deployment,service,route,pvc,networkpolicy -l app.kubernetes.io/part-of=configiq -o yaml > evidence/resources.yaml
oc -n "$NS" get pods -l app.kubernetes.io/part-of=configiq -o json > evidence/pods.json
oc -n "$NS" get events --sort-by=.lastTimestamp > evidence/events.txt
oc -n "$NS" logs deployment/aisimulators --tail=200 > evidence/aisimulators.log
oc -n "$NS" logs deployment/aicostings --tail=200 > evidence/aicostings.log
```

Exclude Secrets, kubeconfig, tokens, and environment dumps. Report StorageClass, URL, source/image identity, admitted SCC, test results, pricing freshness, and optional features that are unconfigured.
