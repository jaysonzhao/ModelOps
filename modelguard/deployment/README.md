# Deployment record

## Target and workload

| Item | Deployed value |
| --- | --- |
| OpenShift project | `modellic` |
| Application route | `https://modelguard-modellic.apps.ocp.qmgmn.sandbox483.opentlc.com` |
| Service | `modelguard.modellic.svc.cluster.local:80` |
| PostgreSQL Service | `modelguard-postgresql.modellic.svc:5432` |
| OAuth client | `modelguard-modellic` |
| OAuth callback | `https://modelguard-modellic.apps.ocp.qmgmn.sandbox483.opentlc.com/api/auth/callback/openshift` |
| OAuth scope | `user:info` |
| Source revision | `b11b29e33055c5b1755c3c0c5b1eae8b5287e04b` |
| Image tag | `b11b29e33055-20261204075119` |
| Image digest | `sha256:02375c14bf42f749685923fa7dbb7ad625c5f8f1b7f01f53bc697746b857fb74` |
| PostgreSQL storage | 10Gi PVC, `gp3-csi`, ReadWriteOnce |
| Runtime security | Restricted SCC; non-root arbitrary UID; service-account token automount disabled |

The same digest is used by the schema Job and web Deployment. PostgreSQL uses the OpenShift-compatible PostgreSQL 16 image. The Route terminates TLS at the edge and redirects HTTP to HTTPS; authentication is handled by ModelGuard, not by a router auth proxy.

## Repository files

- `manifests/access.yaml` — ServiceAccount, Service, and TLS Route.
- `manifests/build.yaml` — binary BuildConfig and ImageStream definition used for the pinned source build.
- `manifests/postgresql.template.yaml` — PostgreSQL workload template with the selected storage class.
- `manifests/postgresql.yaml` — rendered deployed PostgreSQL resources.
- `manifests/schema-job.yaml` — rendered Prisma schema initialization Job.
- `manifests/web.yaml` — rendered application Deployment.
- `evidence/ca-bundle.crt` — non-secret trust bundle for the cluster API and ingress certificate.

OAuthClient and ConfigMap values are documented in the skill procedure. The OAuth client secret, database password/URL, and NextAuth secret are stored only in OpenShift Secrets and are not checked in. Never commit a rendered OAuthClient containing its secret or files from the deployment operator's private work directory.

## Observed live checks

- PostgreSQL Deployment became Ready; its 10Gi PVC bound on `gp3-csi`.
- The Prisma schema Job completed and reported that the database schema was synchronized.
- The ModelGuard web Deployment reached 1/1 Ready under `restricted-v2` with the admitted arbitrary UID.
- Through the public Route, `/api/healthz` returned HTTP 200 and `{"status":"ok"}`; `/api/readyz` returned HTTP 200 and `{"status":"ready"}`.
- `/api/auth/providers` advertised the OpenShift provider and the expected callback URL.
- `/` redirected to `/auth/signin`; the sign-in page presented “Sign in with OpenShift”.
- Anonymous `/api/projects` and `/api/api-keys` requests returned HTTP 401.
- A forged `X-Forwarded-User` header did not authenticate an API request; it returned HTTP 401.
- TLS validation succeeded using `evidence/ca-bundle.crt`.

## Not exercised

No interactive OAuth login or identity transmission was performed. No ModelGuard API key was issued, and no authenticated scan or upload was run. The application is reachable and its unauthenticated boundaries were checked; those remaining flows need a real user session and an explicitly created ModelGuard API key.

## Redeployment

Use [`../skills/deploy-modelguard-openshift/SKILL.md`](../skills/deploy-modelguard-openshift/SKILL.md) and its references for preflight, build, OAuth registration, secret handling, database setup, rollout, and verification. This record is evidence of the deployment at the time noted in Git history; re-check the cluster before using the snapshots as current state. Do not recreate credentials from this repository.
