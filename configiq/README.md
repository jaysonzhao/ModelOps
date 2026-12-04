# ConfigIQ deployment

This folder keeps the ConfigIQ deployment bundle separate from the ModelOps intake and promotion sources.

- [Deployment skill](skills/deploy-configiq-openshift/SKILL.md) and its pinned manifests/references are copied from the supplied `deploy-configiq-openshift.zip`.
- [Deployment files](deployment/) contain the rendered core resources and the narrowly scoped in-cluster ingress policy for the GPU-advisor namespace.

## Target deployment

- Project: `modelsizing`
- OpenShift version: `4.22.22`
- StorageClass: `gp3-csi` (cluster default)
- HTTPS Route: `https://configiq-modelsizing.apps.ocp.qmgmn.sandbox483.opentlc.com`
- In-cluster web URL: `http://configiq-web.modelsizing.svc.cluster.local:3000`
- ConfigIQ recommendation API: `http://configiq-web.modelsizing.svc.cluster.local:3000/api/recommend`
- OpenShift terminates TLS at the Route and redirects HTTP to HTTPS. The same Route exposes the web UI and `/api/*` endpoints. The application has no login; anyone who can reach the cluster router can access it. NetworkPolicy permits port 3000 from the router namespace and from pods in `vllm`.

The current ModelOps `gpu-advisor` Task still expects an OpenAI-compatible endpoint (`/models` and `/chat/completions`) and parses an `options` response. ConfigIQ provides a different REST contract at `/api/recommend`; do not set `advisor-endpoint` to this service until an adapter is added and validated. No intake or promotion Pipeline was changed by this deployment.

The ConfigIQ images are pinned by digest in `skills/deploy-configiq-openshift/assets/configiq-core.yaml`. The deployment uses its CPU simulators; it does not consume a cluster GPU.
