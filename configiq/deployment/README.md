# Live deployment record

Deployed from the bundled ConfigIQ OpenShift skill on 2026-12-04.

## Cluster and access

- OpenShift `4.22.22`; project `modelsizing`
- StorageClass `gp3-csi`; Valkey PVC `configiq-valkey` is Bound at 5 Gi, RWO
- Admitted HTTPS Route: `https://configiq-modelsizing.apps.ocp.qmgmn.sandbox483.opentlc.com`
- Internal web Service: `http://configiq-web.modelsizing.svc.cluster.local:3000`
- Recommendation endpoint: `http://configiq-web.modelsizing.svc.cluster.local:3000/api/recommend`
- The Route uses edge TLS termination and redirects HTTP to HTTPS. `/api/health`, `/api/version`, `/api/catalog`, and `/api/recommend` are available through the Route. The UI returned HTTP 200 and `/api/health` returned `healthy` over HTTPS with certificate validation; HTTP redirects to HTTPS.
- Routed API checks: `/api/catalog` returned HTTP 200; POST `/api/recommend` returned `completed` for the bundled Qwen/Qwen3-32B + H200 + vLLM simulation and recommended one simulated GPU.
- ConfigIQ has no application login, so anyone who can reach the cluster router can access the UI and API. The `configiq-router-to-web` NetworkPolicy allows ingress from the OpenShift router namespace. A temporary local UI/API tunnel is also available with:

  ```bash
  oc -n modelsizing port-forward service/configiq-web 3000:3000
  ```

`configiq-gpu-advisor-ingress` allows TCP/3000 from pods in namespace `vllm` to the ConfigIQ web Pods. Kubernetes NetworkPolicy cannot select a service account, so every Pod in `vllm` can reach this unauthenticated API. Keep the project internal and narrow the policy if the namespace's trust boundary changes.

## Readiness and functional checks

- All four Deployments are `1/1` Available. Pods were admitted under `restricted-v2`, ran as UID `1001150000`, and used the digest-pinned amd64 images.
- Valkey returned `PONG`; `/data` was writable.
- The web Pod reached both the simulator and pricing Services.
- The `vllm` namespace reached `/api/health` through the internal service policy.
- `/api/version` returned ConfigIQ `v0.5.1`, source revision `f700db1901e22aa680c8d45feb9d5aff5d288662`; `/api/health` returned `healthy`.
- `/api/catalog` reported AISim and BLIS available. AISim advertised 10 systems and 93 models; the supplied `Qwen/Qwen3-32B` + `h200_sxm` + `vllm` fixture is present.
- Predict returned numeric simulated TTFT `22.58` ms and TPOT `19.57` ms.
- BLIS Predict for catalog-supported `Qwen/Qwen3-14B` + `h200_sxm` + vLLM 0.31 returned numeric simulated TTFT `58.04` ms, TPOT `12.30` ms, and throughput `72.81` tokens/second, with no warnings.
- Memory returned `completed`, with 151,397,597,184 total simulated GPU bytes and 65,522,892,800 weight bytes.
- Recommend returned `completed` with one simulated GPU and no warnings.
- Pricing endpoints returned 4,713 model records, 14 systems, 81 rented offers and 19 purchased offers. Pricing health was `ok`; all reported sources were fresh except `offers.coreweave`, which had no successful refresh and reported `Collection failed (ValueError); check provider markup.`

These are simulator estimates for the example H200/Qwen workload, not evidence that a physical H200 is installed or that ConfigIQ deployed an inference model. API response evidence is under [`evidence/`](evidence/).

## GPU-advisor integration boundary

This deploys ConfigIQ for later sizing use; it does not change the ModelOps intake or promotion pipelines. The current ModelOps `gpu-advisor` Task expects an OpenAI-compatible `/models` and `/chat/completions` endpoint and parses an `options` response. ConfigIQ exposes a different `/api/recommend` JSON contract. Do not set `advisor-endpoint` to the ConfigIQ service directly; add and validate an adapter before wiring it into the pipeline.

## Redeploy

From the repository root, with `oc` authenticated to the target cluster:

```bash
oc process --local \
  -f configiq/skills/deploy-configiq-openshift/assets/configiq-core.yaml \
  -p STORAGE_CLASS=gp3-csi -p VALKEY_STORAGE=5Gi -o yaml \
  | oc -n modelsizing apply -f -
oc apply -f configiq/deployment/gpu-advisor-ingress.yaml
oc -n modelsizing apply -f configiq/skills/deploy-configiq-openshift/assets/route.yaml
```

The core rendered manifest used for this deployment is `core.rendered.yaml`; the Route template is applied separately after the internal services are ready.
