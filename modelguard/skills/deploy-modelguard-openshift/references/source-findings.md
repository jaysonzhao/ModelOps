# Source findings

Inspected 2026-12-04: [source at b11b29e](https://github.com/TimurRakhmatullin86/modelguard/tree/b11b29e33055c5b1755c3c0c5b1eae8b5287e04b).

| Area | Observed behavior |
| --- | --- |
| Implementation | npm workspace: TypeScript CLI, Next.js App Router web, shared license database |
| Locked versions | Next.js 14.2.35; NextAuth 4.24.15; Prisma Client/CLI 5.22.0 |
| Database | PostgreSQL; User, Account, Session, ApiKey, Project, Scan models |
| Original login | GitHub OAuth; replaced by the supplied OpenShift overlay |
| Scanner | Runs against a local project directory; dashboard accepts result JSON |
| API | Scan/project APIs require API keys; key creation requires an app session |
| Deployment gaps | No Kubernetes manifests, health routes, or Prisma migrations |
| Settings defaults | Save button only updates browser state; use actual CLI flags |
| Issue resolution | Resolve API returns a response without persisting the resolution |
| API keys | Stored in plaintext in DB; no expiry/revocation UI in this revision |
| Model detail authorization | Upstream model-detail page lacks session/owner checks; the overlay adds both before exposing it |

Do not substitute the historical Rust crate or similarly named malware/model-extraction projects for this TypeScript repository. Treat license-rule results as heuristic evidence; review the actual model license before drawing legal conclusions.

## Container and database design

The upstream Dockerfile copies the wrong manifest into its dependency stage, assumes workspace-local `node_modules`, copies an absent `public` folder, and expects `.next/standalone` although standalone output is not configured. Build from the root with the lockfile and use `next start`. Carry the full workspace dependencies, including Prisma CLI, so the schema Job uses the identical image; this trades image size for simpler reproducible packaging.

Use Node 22 and a consistent OS/OpenSSL platform for Prisma generation/runtime. Mount writable `/tmp` and `.next/cache`; keep web's root filesystem read-only. The RHEL PostgreSQL image supports arbitrary UID operation and writes generated configuration outside the PVC, so leave its root filesystem writable. PostgreSQL is one instance with Recreate and a PVC, not an HA database.

## Authentication design

Use NextAuth custom OAuth 2 support, not OIDC discovery. The integrated OpenShift server returns no OIDC ID token for this flow.

| Setting | Value |
| --- | --- |
| Provider | `openshift` |
| Authorization/token | Discovered issuer plus `/oauth/authorize` and `/oauth/token` |
| User info | `https://kubernetes.default.svc/apis/user.openshift.io/v1/users/~` |
| Scope and client restriction | `user:info`; `scopeRestrictions: [{literals: ["user:info"]}]` |
| Client authentication/checks | `client_secret_post`; state and PKCE S256 |
| Identity | User `metadata.uid`; display `fullName` or `metadata.name` |
| Email | null; no fabricated address or unsafe email account linking |
| App session ID | Prisma User ID, preserving owner-scoped queries |
| Callback | `https://<route-host>/api/auth/callback/openshift` |

Existing GitHub users are different provider accounts; do not merge by display name. Scope existing data migration separately. OAuth tokens are not included in the browser session response, but the Prisma adapter may persist Account token fields; protect database access and backups. API keys and app sessions have lifecycles independent of cluster credentials.

## Sources

- [Source manifest](https://github.com/TimurRakhmatullin86/modelguard/blob/b11b29e33055c5b1755c3c0c5b1eae8b5287e04b/package.json), [Dockerfile](https://github.com/TimurRakhmatullin86/modelguard/blob/b11b29e33055c5b1755c3c0c5b1eae8b5287e04b/packages/web/Dockerfile), [Prisma schema](https://github.com/TimurRakhmatullin86/modelguard/blob/b11b29e33055c5b1755c3c0c5b1eae8b5287e04b/packages/web/prisma/schema.prisma).
- [OpenShift 4.22 OAuth client registration](https://docs.redhat.com/en/documentation/openshift_container_platform/4.22/html/authentication_and_authorization/configuring-oauth-clients).
- [OAuth discovery and PKCE](https://docs.redhat.com/en/documentation/openshift_container_platform/4.22/html/authentication_and_authorization/configuring-internal-oauth).
- [OAuthClient API](https://docs.redhat.com/en/documentation/openshift_container_platform/4.22/html/oauth_apis/oauthclient-oauth-openshift-io-v1).
- [NextAuth OAuth configuration](https://next-auth.js.org/configuration/providers/oauth).
- [OpenShift images](https://docs.redhat.com/en/documentation/openshift_container_platform/4.22/html-single/images/index), [SCCs](https://docs.redhat.com/en/documentation/openshift_container_platform/4.22/html/authentication_and_authorization/managing-pod-security-policies).
- [PostgreSQL image configuration](https://github.com/sclorg/postgresql-container/blob/master/src/root/usr/share/container-scripts/postgresql/README.md).
- [Next.js support](https://nextjs.org/support-policy), [Node.js releases](https://nodejs.org/en/about/previous-releases).

At inspection, Next.js 14 is unsupported and Node 20 is EOL. Node 22 is supported. This overlay changes the Node base and login but does not modernize all dependencies. Test a maintained Next.js upgrade before treating this baseline as production ready.
