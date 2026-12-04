# ModelGuard on OpenShift

This folder holds the pinned upstream deployment skill, non-secret OpenShift manifests, and the deployment record for the ModelGuard app in project `modellic`.

## Live deployment

- Dashboard: [https://modelguard-modellic.apps.ocp.qmgmn.sandbox483.opentlc.com](https://modelguard-modellic.apps.ocp.qmgmn.sandbox483.opentlc.com)
- Namespace: `modellic`
- Upstream source revision: `b11b29e33055c5b1755c3c0c5b1eae8b5287e04b`
- Deployed image digest: `sha256:02375c14bf42f749685923fa7dbb7ad625c5f8f1b7f01f53bc697746b857fb74`
- Deployment details and observed checks: [deployment record](deployment/README.md)

## Contents

- [`skills/deploy-modelguard-openshift/`](skills/deploy-modelguard-openshift/) — skill, deployment procedure, verification guide, pinned source findings, and OpenShift compatibility overlay.
- [`deployment/manifests/`](deployment/manifests/) — non-secret BuildConfig/ImageStream, access, PostgreSQL, schema Job, and web workload manifests.
- [`deployment/evidence/ca-bundle.crt`](deployment/evidence/ca-bundle.crt) — public cluster/API and ingress CA certificates used for TLS validation.
- `deployment/image-tag.txt`, `deployment/image-ref.txt`, and `deployment/schema-job-name.txt` — non-secret identifiers for the deployed build and schema job.

Read the skill's `SKILL.md` and linked references before redeploying, upgrading, creating API keys, or uploading scans. OAuth client and database credentials are held in OpenShift Secrets and are intentionally absent from this repository.

## Verification boundary

The live HTTPS route, health/readiness endpoints, OpenShift provider metadata, anonymous API rejection, and forged-header rejection were verified. The sign-in page is available. An interactive OpenShift login, API-key creation, and authenticated scan/upload were not performed, so those user workflows are not claimed as tested.

The pinned upstream uses Next.js 14.2.35, which is outside the upstream support lifecycle. Review and upgrade that dependency before treating this deployment as production-supported.
