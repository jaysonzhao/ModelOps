import type { OAuthConfig } from 'next-auth/providers/oauth';

export interface OpenShiftProfile {
  metadata: { uid: string; name: string };
  fullName?: string;
}

export function OpenShiftProvider(): OAuthConfig<OpenShiftProfile> {
  const issuer = (process.env.OPENSHIFT_OAUTH_ISSUER ?? 'https://oauth.invalid').replace(/\/$/, '');
  const api = (process.env.OPENSHIFT_API_URL ?? 'https://kubernetes.default.svc').replace(/\/$/, '');
  return {
    id: 'openshift',
    name: 'OpenShift',
    type: 'oauth',
    issuer,
    clientId: process.env.OPENSHIFT_OAUTH_CLIENT_ID ?? '',
    clientSecret: process.env.OPENSHIFT_OAUTH_CLIENT_SECRET ?? '',
    authorization: { url: `${issuer}/oauth/authorize`, params: { scope: 'user:info' } },
    token: `${issuer}/oauth/token`,
    userinfo: `${api}/apis/user.openshift.io/v1/users/~`,
    client: { token_endpoint_auth_method: 'client_secret_post' },
    checks: ['pkce', 'state'],
    idToken: false,
    httpOptions: { timeout: 10000 },
    profile(profile) {
      if (!profile.metadata?.uid || !profile.metadata?.name) {
        throw new Error('OpenShift User response is missing metadata.uid or metadata.name');
      }
      return {
        id: profile.metadata.uid,
        name: profile.fullName || profile.metadata.name,
        email: null,
        image: null,
      };
    },
  };
}

export function isAllowedOpenShiftUser(profile: unknown): boolean {
  const user = profile as OpenShiftProfile | undefined;
  if (!user?.metadata?.uid || !user.metadata.name) return false;
  const allowed = (process.env.OPENSHIFT_ALLOWED_USERS ?? '')
    .split(',').map(name => name.trim()).filter(Boolean);
  return allowed.length === 0 || allowed.includes(user.metadata.name);
}
