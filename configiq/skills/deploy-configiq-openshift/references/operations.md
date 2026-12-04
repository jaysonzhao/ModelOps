# Operations and optional features

Contents: image selection; source builds; disconnected deployments; diagnostics; optional MCP; optional assistant and classifiers; observability; upgrade and cleanup.

## Image selection and refresh

Default to the digest pins bundled with this skill. The revision is a reviewed `main` snapshot with a successful four-image build, not a release guarantee. Upstream publishes candidates as `sha-<12-character-commit>`, main as `dev`, and releases as `X.Y.Z`/`latest`. A candidate tag can remain after a failed smoke test. Require the corresponding build run to have succeeded; existence of a tag alone is insufficient.

For a user-requested refresh, inspect current source, Containerfiles, workflow, API adapters, and schemas. Read the repository's AGENTS.md before any source edits. Resolve each selected image with a registry reader such as `skopeo`; it is optional tooling, not required for deploying the bundled pins.

```bash
export REF_TAG=sha-f700db1901e2
skopeo inspect --override-os linux --override-arch amd64 \
  "docker://ghcr.io/redhat-performance/configiq:$REF_TAG" | jq '{Digest,Architecture,Os,Labels}'
skopeo inspect --override-os linux --override-arch amd64 \
  "docker://ghcr.io/redhat-performance/aisimulators:$REF_TAG" | jq '{Digest,Architecture,Os,Labels}'
skopeo inspect --override-os linux --override-arch amd64 \
  "docker://ghcr.io/redhat-performance/aicostings:$REF_TAG" | jq '{Digest,Architecture,Os,Labels}'
```

Require the same `org.opencontainers.image.revision` for the application set, Linux/amd64, and matching upstream build provenance. Save immutable digest references, then override `WEB_IMAGE`, `SIM_IMAGE`, and `COST_IMAGE` together when rendering. Resolve optional `MCP_IMAGE` the same way. Do not assume two independently moving tags are compatible.

The baseline uses the upstream Valkey image family used by ConfigIQ CI, with a verified 8.x digest. Upstream Compose instead shows `registry.redhat.io/rhel9/valkey-8`. If using that Red Hat image, check registry entitlement, its actual startup command, config, and writable data path before adapting the manifest; do not simply swap image names under the community image's command and volume contract.

## Build from source if the chosen images are unavailable

Build on a Linux/amd64 host using Podman or Docker and a writable image registry. Do not install a privileged builder in the application namespace just to build these images. Plan for multi-gigabyte images and dependency caches. Inspect disk space first.

```bash
df -h .
git clone https://github.com/redhat-performance/configiq.git configiq-source
cd configiq-source
git checkout --detach f700db1901e22aa680c8d45feb9d5aff5d288662
git rev-parse HEAD
export IMAGE_PREFIX='quay.io/<your-organization>'
export BUILD_TAG=ocp422-f700db1901e2

podman build --platform linux/amd64 -f Containerfile \
  -t "$IMAGE_PREFIX/configiq:$BUILD_TAG" .
podman build --platform linux/amd64 -f services/aisimulators/Containerfile \
  -t "$IMAGE_PREFIX/aisimulators:$BUILD_TAG" .
podman build --platform linux/amd64 -f services/aicostings/Containerfile \
  -t "$IMAGE_PREFIX/aicostings:$BUILD_TAG" .
podman push "$IMAGE_PREFIX/configiq:$BUILD_TAG"
podman push "$IMAGE_PREFIX/aisimulators:$BUILD_TAG"
podman push "$IMAGE_PREFIX/aicostings:$BUILD_TAG"
```

Use the **repository root** as all build contexts: Python services copy the shared `services/configiq-py` package and LICENSE. Retain `.git` in the context for web build metadata; upstream deliberately does not ignore it. Use existing registry authentication and resolve the resulting digests before deployment. Do not embed credentials into build files.

The web build uses Node 24 and Next.js standalone output. AISimulators builds a pinned BLIS binary with the pinned Go toolchain, vendors a pinned llm-d rendering tree, installs kustomize and the pinned AISim wheel, and warms simulator data. AICostings also installs that wheel and warms data. Preserve those upstream gates. Building locally is not evidence that arbitrary-UID runtime or the full OpenShift stack has been tested.

The vendored llm-d tree supports generating deployment artifacts; it does not require installing llm-d to run ConfigIQ. Generated inference manifests are a separate task and must be reviewed for their own platform prerequisites.

## Disconnected deployments

Mirror the verified application images and the Valkey digest into the reachable registry using `skopeo copy --all` or the organization's approved tooling. Record destination digests; use those exact references when rendering. Mirror a source-build dependency set only if rebuilding offline is needed; the prebuilt runtime images avoid that much larger requirement.

Keep the baked AISim data root intact. `AISIM_DATA_OFFLINE=1` covers its prepared data, not every feature. BLIS reads an embedded catalog; AISim can still need model configuration from Hugging Face, the web comparison pages can need benchmark snapshots, and AICostings cannot refresh public prices without egress. Supply approved model config inputs/data mirrors where supported. Report unavailable external prices and datasets honestly; do not claim full offline functionality because all Pods start.

## Diagnostics

```bash
oc -n "$NS" get pods,pvc,service,endpointslice -o wide
oc -n "$NS" get events --sort-by=.lastTimestamp
oc -n "$NS" describe deployment configiq-web
oc -n "$NS" describe deployment aisimulators
oc -n "$NS" logs deployment/configiq-web --tail=200
oc -n "$NS" logs deployment/aisimulators --tail=200
oc -n "$NS" logs deployment/aicostings --tail=200
oc -n "$NS" logs deployment/configiq-valkey --tail=200
```

For a restarting Pod, select its name and use `oc logs <pod> --previous`. Inspect ReplicaSet events when admission prevents any Pod from being created.

| Symptom | Check and remedy |
|---|---|
| ImagePullBackOff | Check digest availability, pull-secret access, registry redirects/CA, node architecture, and node image disk. Never silently fall back to a different tag. |
| Pending PVC | Inspect StorageClass, quota, provisioner events, capacity, topology, and WaitForFirstConsumer. Do not delete the claim to retry. |
| SCC rejection or permission denied | Inspect actual SCC, namespace UID/fsGroup ranges, failing path, and CSI behavior. Remove fixed UID/GID values; fix image/path access. Preserve restricted admission. |
| Simulator data unavailable/offline failure | Check `/app/.cache/aisim/data`, absence of masking mounts, image revision, and dataset fingerprint prewarm. Roll back or rebuild a coherent image. Do not enable downloads blindly to conceal a broken image. |
| Web reachable only on unusual hostname | Confirm `HOSTNAME=0.0.0.0` and `PORT=3000`, Service port, endpoints, and router NetworkPolicy. |
| Health returns 200 but UI fails | Read `.status`; check both gateway URLs, `/api/catalog`, then a real prediction. Pricing requires its own checks. |
| `/api/catalog` 502 | Check `/simulators`, `/systems`, `/models`, `/backends`, and default-simulator availability; confirm matching web/API revisions. |
| BLIS 422/503 | Inspect declared model/system/backend support, `blis version --json`, and `blis catalog list --json` inside the simulator Pod. Never replace BLIS with AISim silently. |
| Memory or recommendation 400/422 | Check the frontend request schema, simulator capabilities, model identity, backend version, and precision. UI `/api/memory` is adapted and is not identical to upstream `/memory`. |
| Pricing is empty or stale | Check Valkey connectivity and collector logs, outbound provider access, background refresh completion, and per-source last_error/stale. Keep AICostings at one replica. |
| 504 after roughly 90 seconds | Check search budget, CPU throttling, and simulator parallelism. The application timeout is 90 seconds even if Route timeout is 120 seconds. |
| OOMKilled / long cold start | Measure RSS and image pull/startup separately. Increase simulator/pricing memory or reduce worker/concurrent-search counts based on evidence. |
| Route 503 | Verify Pod readiness, Service endpoints, route admission, and router-to-web ingress policy. Do not disable readiness merely to show a page. |
| Tested models unavailable | The classifier bundle and Triton are optional and are not included in core deployment. |
| Assistant 401 or missing | This revision has no bearer-token setting for its chat-completion request; an authenticated MaaS URL is not a drop-in endpoint. |

## Optional MCP gateway

Use the supplied template after core validation. It has one process and one replica to preserve session state. Default access is localhost port-forward; the baseline ingress policy intentionally allows no arbitrary MCP clients.

```bash
oc process --local -f configiq-mcp.yaml -o yaml > mcp.rendered.yaml
oc -n "$NS" apply --dry-run=server -f mcp.rendered.yaml
oc -n "$NS" apply -f mcp.rendered.yaml
oc -n "$NS" rollout status deployment/configiq-mcp --timeout=10m
oc -n "$NS" port-forward --address=127.0.0.1 service/configiq-mcp 8090:8090
```

From another terminal, check `http://127.0.0.1:8090/health`. Connect an MCP client to `http://127.0.0.1:8090/mcp/http` (Streamable HTTP) or `/mcp` (SSE), initialize a session, list tools, and run one sizing request. An HTTP GET alone does not verify the MCP protocol. For an authorized in-cluster consumer, add a NetworkPolicy selecting that exact namespace and client Pod labels for TCP 8090; do not expose all namespaces or a public unauthenticated MCP Route by default.

## Optional assistant and tested-model classifiers

These features require inputs beyond core deployment:

| Feature | Requirements and configuration |
|---|---|
| In-app question assistant | A functioning OpenAI-compatible model endpoint that supports the assistant's tool-calling request; `ASSISTANT_ENABLED=true`, `ASSISTANT_MODEL`, and `ASSISTANT_INFERENCE_URL` as the server base URL without `/v1`. |
| Tested-model dashboards | Approved bundle with `registry.json`, dashboard files, schema v2 metadata, and corresponding classifier artifacts. Mount web bundle read-only at `/tested-models`; set `TESTED_MODELS_DIR` if different. |
| Classifier verdicts | Triton with FIL backend serving the matching bundle's `triton/` directory at `/models`, plus `TRITON_INFERENCE_URL=http://<service>:8000`. Validate `/v2/health/ready`, model inventory, and `/api/tested-models/classify`. |
| Private InferenceX comparison snapshot | Authorized data/token and `INFERENCEX_HF_TOKEN` from a Secret; this is unrelated to the core simulator or assistant endpoint. |

Read pinned `docs/tested-models.md`, `services/tritonserver/README.md`, `lib/assistant/config.ts`, and `app/api/assistant/route.ts` before implementing either model-serving extension. The upstream Triton image includes FIL and a separate vLLM installation; Triton FIL and the assistant are **different server processes**. Do not point an OpenAI chat request at a FIL `/v2` server.

At this revision the assistant request sends Content-Type and Accept but no Authorization header. For OpenShift AI MaaS endpoints requiring API keys, implement and test a server-side Secret-backed authorization change or an approved authenticated adapter first. Do not invent `ASSISTANT_API_KEY` support. Do not place tokens in public browser variables or URLs.

Do not mount hostPath bundles from upstream's VM instructions. Use an image carrying the immutable bundle, or correctly populated PVCs/init containers. Web and Triton mount different portions of the same versioned bundle; account for RWO/RWX placement or separate copies. Verify the selected Triton runtime's GPU/driver/resource and arbitrary-UID requirements independently; core CPU-only compatibility does not establish classifier/assistant compatibility. Do not create a fake empty registry to make the UI appear validated.

## Observability

Inspect `/api/metrics` on the webapp and `/metrics` on both APIs. For OpenShift user workload monitoring, first verify that it is enabled and the ServiceMonitor CRD exists. If requested, add ServiceMonitors for named Service port `http` and allow only the actual monitoring namespace/Pod selectors through ingress NetworkPolicy.

The baseline simulator uses one worker per Pod to avoid scraping a random worker's process counters. Keep pricing and MCP at one process. Configure `OTEL_EXPORTER_OTLP_ENDPOINT` only when a reachable collector exists, adding correct CA/protocol settings. A collector or Tempo installation is not a core prerequisite. Do not interpret ConfigIQ's simulated TTFT/TPOT as live vLLM GPU telemetry.

## Upgrade, rollback, and cleanup

Preserve the previous rendered manifest and image digests before upgrade. Back up Valkey through the organization's PVC snapshot/Valkey backup method, with a tested restore plan. Do not copy live AOF files and call them a consistent backup.

Deploy compatible API images and validate catalogs/offers before updating the web image. Use `oc set image` with verified digest references, wait for rollout, then run the functional checks again. Keep the deployment manifest in sync with the intended final images. During a breaking API change, plan a maintenance window. Restart the web Deployment after ConfigMap environment changes; existing processes do not reread their environment.

Prefer reapplying the previous coherent rendered manifest to undoing independent components arbitrarily. A previous image alone may not match a newly changed configuration or PVC format. Never downgrade a datastore across incompatible data formats without a verified restore procedure.

To remove **only these application resources** after an explicit cleanup request:

```bash
oc -n "$NS" delete deployment,service,configmap,serviceaccount,networkpolicy,route \
  -l app.kubernetes.io/part-of=configiq
```

This preserves `configiq-valkey` PVC. Delete that claim only when the user explicitly requests data deletion and any required backup is complete. Do not delete the namespace or cluster-level resources as routine cleanup.
