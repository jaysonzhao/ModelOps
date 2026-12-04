---
name: deploy-configiq-openshift
description: Deploy, validate, upgrade, and troubleshoot redhat-performance/configiq on OpenShift Container Platform 4.22.22. Use for ConfigIQ inference sizing, GPU comparison, and cost modeling deployments with the Next.js webapp, AISimulators (AISim and BLIS), AICostings, persistent Valkey, an HTTPS Route, restricted SCCs, and optional MCP access. Includes pinned container images, native OpenShift YAML, functional API checks, and source-build or disconnected guidance.
---

# Deploy ConfigIQ on OpenShift 4.22.22

Deploy the core application with plain `oc` commands and YAML. Do not install an inference model, OpenShift AI, a GPU Operator, llm-d, or a database operator as prerequisites: core sizing runs on CPUs. Keep optional model serving and tested-model classifiers separate.

## Source baseline and scope

Use the reviewed source revision `f700db1901e22aa680c8d45feb9d5aff5d288662` from [redhat-performance/configiq](https://github.com/redhat-performance/configiq/tree/f700db1901e22aa680c8d45feb9d5aff5d288662), reviewed 4 December 2026. The supplied image digests all report this revision and have a successful upstream image-build run. This is a pinned `main` snapshot, not a claim that package version `0.5.0` is a matching release tag.

Treat this as an OpenShift adaptation of upstream's Podman/systemd deployment. Do not claim Red Hat product certification or a successful live OpenShift deployment based on source inspection, upstream CI, or local template validation. Record actual cluster checks separately.

Read these bundled files as needed:

- [Deployment and functional checks](references/deploy-and-verify.md): execute for every deployment.
- [Operations and optional features](references/operations.md): use for image refreshes, source builds, troubleshooting, MCP, assistant/classifier prerequisites, upgrades, and cleanup.
- [Source findings](references/source-findings.md) and [image pins](references/image-pins.json): use to review assumptions or update this skill.
- [Core template](assets/configiq-core.yaml), [Route](assets/route.yaml), [optional MCP template](assets/configiq-mcp.yaml), and the three JSON request fixtures: copy to the deployment work directory before editing.

## Deployment topology

| Workload | Container | Port | Role |
|---|---|---:|---|
| `configiq-web` | `ghcr.io/redhat-performance/configiq` | 3000 | Next.js UI and same-origin API proxies |
| `aisimulators` | `ghcr.io/redhat-performance/aisimulators` | 7860 | AISim and BLIS CPU simulation |
| `aicostings` | `ghcr.io/redhat-performance/aicostings` | 8080 | Pricing collection and API |
| `configiq-valkey` | `docker.io/valkey/valkey` | 6379 | Persistent pricing cache; internal access only |
| `configiq-mcp` (optional) | `ghcr.io/redhat-performance/configiq-mcp` | 8090 | One-process MCP gateway |

Expose only the web Service through the supplied edge-TLS Route. The browser calls the webapp, which calls internal Services. Valkey accepts only AICostings traffic through NetworkPolicy. Preserve DNS and required outbound HTTPS; the baseline restricts ingress and does not introduce an egress allowlist.

Upstream has no application login. The Route supplies HTTPS, not authentication. Use the cluster's default Route for the usual deployment, or the user's existing internal ingress/access controls when private access is required. Resolve any explicitly required access restriction before exposing the Route. Do not expose the simulator, pricing API, Valkey, or MCP publicly by default.

## Execution workflow

1. Inspect the current `oc` context and server, verify OpenShift **4.22.22**, and inventory existing `configiq` resources before changing them. Do not upgrade the cluster. Use an existing authorized project or create `configiq` when permitted. Discover the StorageClass and available Linux/amd64 nodes. Ask only for unresolved inputs.
2. Read `references/deploy-and-verify.md`. Copy the assets into a task work directory. Resolve `STORAGE_CLASS`, keep the verified digest defaults, and render with `oc process --local`. Render a concrete manifest before server-side dry-run and apply.
3. Apply the core resources, then wait for Valkey, AISimulators, AICostings, and the webapp. Inspect events and PVC binding before increasing timeouts. Do not wait for a `WaitForFirstConsumer` PVC before creating its consumer Pod.
4. Verify container identities, SCC admission, non-root execution, internal service connectivity, simulator catalogs, and pricing freshness. Run the supplied Predict, Memory, and Recommend requests through the web proxy and validate JSON content.
5. Apply and verify the HTTPS Route when the intended ingress audience is established. Retest the web API through that Route. Report which optional capabilities remain unconfigured.
6. Report the URL, namespace, image digests/source revision, storage, admitted SCC, API test outcomes, pricing freshness, and any unresolved feature limitation. Distinguish `deployed`, `ready`, and `functionally verified`.

## OpenShift constraints

- Require **Linux/amd64** for the supplied Python images: their compiled AISim wheel is x86-64 only. Schedule the supplied stack on amd64 nodes. Modeling an H20, H200, or other GPU does not require that GPU in the cluster.
- Keep `allowPrivilegeEscalation: false`, drop `ALL` capabilities, and use `RuntimeDefault` seccomp. Leave `runAsUser`, `runAsGroup`, `fsGroup`, and SELinux labels to admission. The upstream application images already support arbitrary UIDs with group-0 permissions.
- Discover the actual admitted SCC. OpenShift 4.22 documents both `restricted-v2` and `restricted-v3`; `restricted-v3` requires Pod user namespaces. Do not set `hostUsers: true`, hardcode UID 1001, grant `anyuid`/`privileged`, or modify default SCCs to fix a permission failure.
- Do not mount an empty volume over `/app`, `/opt/venv`, or `/app/.cache/aisim/data`. Both Python images carry a prepared AISim data root and set `AISIM_DATA_OFFLINE=1`. Masking it breaks startup. `HOME` and Hugging Face runtime cache use `/tmp`; that cache is separate from the baked simulator data.
- Keep `HOSTNAME=0.0.0.0` and `PORT=3000` for the standalone Next.js server. Set runtime server variables `AISIMULATORS_GATEWAY_URL` and `AICOSTINGS_GATEWAY_URL`; do not invent a browser-facing `NEXT_PUBLIC_*` backend setting.
- Keep AICostings at one replica because it embeds a scraper scheduler. Keep Valkey at one replica with `Recreate` and one RWO PVC. This baseline is not a highly available datastore.
- Run AISimulators with one Uvicorn worker per Pod in this baseline, overriding upstream's two workers. This reduces duplicate data loading and gives each Pod one coherent process metrics endpoint. Scale replicas only after functional and memory checks.
- Keep web liveness independent of external services. The supplied readiness probe inspects `/api/health` JSON: HTTP 200 alone is insufficient. Check pricing separately because web health covers only simulator connectivity.
- Preserve the timeout hierarchy: simulator search budgets < web simulator timeout (90 seconds) < Route timeout (120 seconds). Increasing the Route timeout cannot extend an application or simulator deadline.

## Resource starting point

Use these as editable initial allocations, not measured production sizing:

| Workload | CPU request / limit | Memory request / limit |
|---|---|---|
| Web | 250m / 1 | 512Mi / 1Gi |
| Simulator | 1 / 4 | 4Gi / 8Gi |
| Pricing | 250m / 2 | 1Gi / 4Gi |
| Valkey | 100m / 500m | 256Mi / 1Gi |

Reserve about 1.6 requested CPUs and 5.75 GiB requested memory, plus platform overhead and rollout headroom. Start with a 5Gi Valkey PVC. The two Python images together contain about 2.5 GiB of compressed layers at this revision; allow substantial node image-filesystem headroom for unpacking and upgrades. Large searches and concurrent users need measured tuning.

## Completion requirements

Do not stop at a rendered manifest or a `Running` Pod when asked to deploy. Complete the authorized live work until the functional checks pass or report the concrete blocker. When only asked to prepare a skill or manifest, do not claim cluster testing or mutate a cluster.

Require all core Pods Ready, a bound PVC, successful JSON assertions for the catalog and three functional requests, and a working Route when enabled. Treat failed/empty/unsupported simulator responses as findings; never fabricate a result or silently substitute a simulator. Report individual failed pricing sources even when `/health` returns `status: ok`.

Leave the help assistant disabled without a working model endpoint. Leave tested-model validation unavailable without its registry, dashboards, model repository, and classifier service. These optional features must not be presented as verified simply because the core UI loads.
