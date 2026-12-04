import type { NextAuthOptions } from 'next-auth';
import { PrismaAdapter } from '@next-auth/prisma-adapter';
import { prisma } from './prisma';
import { OpenShiftProvider, isAllowedOpenShiftUser } from './openshift';

export const authOptions: NextAuthOptions = {
  adapter: PrismaAdapter(prisma),
  providers: [OpenShiftProvider()],
  session: { strategy: 'jwt', maxAge: 3600 },
  callbacks: {
    async signIn({ account, profile }) {
      return account?.provider === 'openshift' && isAllowedOpenShiftUser(profile);
    },
    async session({ session, token }) {
      if (session.user && token.sub) {
        (session.user as Record<string, unknown>).id = token.sub;
      }
      return session;
    },
  },
  pages: { signIn: '/auth/signin' },
};
