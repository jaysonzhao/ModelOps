import { NextResponse } from 'next/server';
import { prisma } from '@/lib/prisma';
export const dynamic = 'force-dynamic';
export async function GET() {
  const required = ['DATABASE_URL', 'NEXTAUTH_URL', 'NEXTAUTH_SECRET',
    'OPENSHIFT_OAUTH_ISSUER', 'OPENSHIFT_OAUTH_CLIENT_ID', 'OPENSHIFT_OAUTH_CLIENT_SECRET'];
  if (required.some(key => !process.env[key])) {
    return NextResponse.json({ status: 'not-ready' }, { status: 503 });
  }
  try {
    // Check schema initialization as well as database connectivity.
    await prisma.user.findFirst({ select: { id: true } });
    return NextResponse.json({ status: 'ready' }, { headers: { 'Cache-Control': 'no-store' } });
  } catch {
    return NextResponse.json({ status: 'not-ready' }, { status: 503 });
  }
}
