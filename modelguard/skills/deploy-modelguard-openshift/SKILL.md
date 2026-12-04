---
name: deploy-modelguard-openshift
description: Deploy TimurRakhmatullin86/modelguard on OpenShift 4.22.22 with native OpenShift OAuth sign-in, PostgreSQL persistence, an internal ClusterIP Service, and an HTTPS Route. Use to install, verify, upgrade, or troubleshoot the ModelGuard license-compliance dashboard and scan-upload API, including OpenShift authentication, arbitrary-UID containers, database initialization, and CLI integration.
---

# Deploy ModelGuard on OpenShift 4.22.22

Deploy the TypeScript CLI and Next.js dashboard from https://github.com/TimurRakhmatullin86/modelguard. Use OpenShift OAuth for browser sign-in and ModelGuard API keys for automation. Build from inspected revision `b11b29e33055c5b1755c3c0c5b1eae8b5287e04b` unless the user requests an upgrade. Read [source findings](references/source-findings.md) before changing versions.

## Intended application

- Deploy the dashboard, PostgreSQL 16, persistent storage, a schema Job, a ClusterIP Service, and an edge-TLS Route with HTTP-to-HTTPS redirection.
- Replace GitHub login with the bundled OpenShift provider and sign-in button. Register a dedicated OAuthClient with the exact callback URL, `user:info` scope restriction, state validation, and PKCE. Use the existing cluster identity providers; do not reconfigure cluster authentication.
- Preserve Prisma-backed users, project ownership, scan history, and API-key creation in Settings. Map OpenShift `metadata.uid` to the external identity and the Prisma user ID to the app session.
- Apply the bundled model-detail page fix: the upstream page lacks authentication and ownership checks. Verify both parent project and nested model URLs.
- Request no Kubernetes write permissions and mount no service-account token. Use the login user's scoped OAuth token only to retrieve their OpenShift User resource.
- Preserve API-key access to `/api/scan`, `/api/projects`, and `/api/projects/{id}/issues`. Browser sessions and API keys are different credentials.
- Use visible `oc`, shell, and YAML commands; do not hide deployment in a Python wrapper.

| Consumer | Address | Authentication |
| --- | --- | --- |
| Browser | `https://<route-host>/` | Sign in with OpenShift |
| External automation | `https://<route-host>/api/scan` | ModelGuard API-key bearer token |
| In-cluster automation | `http://modelguard.<namespace>.svc.cluster.local/api/scan` | Same ModelGuard API key |
| PostgreSQL | `modelguard-postgresql.<namespace>.svc:5432` | Database Secret; no Route |

Use the HTTPS Route for browser login. Keep `NEXTAUTH_URL` on that canonical HTTPS address even when automation uses the Service. The supplied Service uses HTTP internally; use the HTTPS Route when API encryption is required, or implement service TLS as a separate change.

## Prepare

1. Read [deployment commands](references/deploy.md). Resolve `SKILL_DIR` to this skill's actual directory.
2. Check cluster version, namespace ownership, storage class, registry, build permissions, and availability of the integrated OAuth server. Target 4.22.22; report the actual version.
3. Discover OAuth metadata. A cluster using direct external OIDC might not run the integrated OAuth server; adapt to its actual identity provider instead of fabricating an OAuthClient.
4. Default to namespace `modelguard`, one web replica, one PostgreSQL replica, and a 10 GiB PVC. Resource requests are initial estimates. A GPU and OpenShift AI are not required.
5. Check permission for cluster-scoped OAuthClient registration. Deployment authorization covers this application-specific registration when the caller has permission. If an administrator must do it, prepare the exact manifest and identify that single prerequisite; continue independent preparation.

## Deploy

Follow [deployment commands](references/deploy.md) in order:

1. Inspect the pinned checkout and copy `assets/overlay/` into a clean source tree. Keep credentials outside the build context.
2. Use the supplied Dockerfile. Build locked npm workspaces with Node 22, generate Prisma Client, and use `next start` with the complete workspace. Keep Prisma CLI for the schema Job.
3. Create the Service and Route, discover the Route host, then configure OAuth. Store random credentials in Secrets and reuse them on reruns.
4. Build the API/OAuth CA bundle from trusted cluster configuration. Set `NODE_EXTRA_CA_CERTS`. Never disable certificate validation or default to `curl -k`.
5. Build with a binary BuildConfig and resolve the resulting image digest. Use the same digest for the schema Job and web Deployment.
6. Deploy the OpenShift-compatible RHEL PostgreSQL image with its PVC at `/var/lib/pgsql/data`. Allow only web/schema pods into the database.
7. Initialize a **new database** with `prisma db push --skip-generate`; upstream has no migration directory. Require Job completion before starting web. For an existing database, back up and review schema changes. Never add `--accept-data-loss` or `--force-reset`.
8. Leave `runAsUser`, `runAsGroup`, and `fsGroup` to restricted SCC admission. Drop all capabilities, forbid privilege escalation, and use RuntimeDefault seccomp. Inspect the actual SCC; 4.22 clusters can select restricted-v3 as well as restricted-v2.

Do not grant `anyuid`, `privileged`, or cluster-admin to the application. NextAuth inside the application performs login; the Route is not an authentication proxy. Direct Service access still encounters application authentication.

## Verify

Run [verification and operations](references/verify-and-operate.md). Require these outcomes before declaring a live deployment complete:

- PostgreSQL is ready, schema Job completed, and web rollout is available.
- `/api/healthz` and `/api/readyz` return 200 through Service and Route. Readiness checks the User table; liveness is independent of database availability.
- Anonymous dashboard requests redirect to sign-in. Anonymous API requests return JSON 401. A forged `X-Forwarded-User` header does not create a session.
- `/api/auth/providers` advertises only `openshift`.
- An actual browser completes OpenShift login and callback, opens the dashboard, and creates a key in Settings. A build or sign-in page alone does not prove OAuth works.
- A CLI scan produces JSON, uploads with HTTP 201, is returned by `/api/projects`, and appears in the same user's dashboard. Test Route and Service paths.
- A second user's key cannot retrieve the first user's project issues. Preserve owner filters during customization.

By default any authenticated cluster user can sign in and gets their own ModelGuard data. Optional `OPENSHIFT_ALLOWED_USERS` restricts sign-in by exact username. Kubernetes namespace RBAC is not automatically mapped to ModelGuard permissions. App sessions last one hour; app logout does not end cluster SSO. ModelGuard keys remain independent of cluster login and token revocation.

## Maintain and report

Read [source findings](references/source-findings.md) and [operations](references/verify-and-operate.md) before upgrades. Preserve Secrets and PVC; review source overlays against changed revisions, update dependencies deliberately, review DB changes, and retain the previous image digest.

When requested, issue an API token for the intended owner after their first login, store it securely, and provide the retrieval command or the newly issued key through an explicitly authorized private response. Never expose OAuthClient/database secrets or embed tokens in reports.

Report namespace, source revision, image digest, Route, Service DNS/port, OAuthClient/callback, PVC, admitted SCC, scan outcome, token Secret/retrieval details, and outstanding checks. Separate local validation from actual OpenShift testing. The pinned upstream uses Next.js 14, which is outside upstream support; this packaging is not a dependency modernization or production certification.
