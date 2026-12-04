import { NextRequest, NextResponse } from 'next/server';
import { prisma } from '@/lib/prisma';
import { LicenseCheckError, runLicenseCheck, validateInput } from '@/lib/license-check';

export const runtime = 'nodejs';
export const dynamic = 'force-dynamic';

const NO_STORE = { 'Cache-Control': 'no-store' };
const BODY_LIMIT = 4096;

function response(status: number, code: string, message: string) {
  return NextResponse.json({ status: 'failed', error: { code, message } }, { status, headers: NO_STORE });
}

async function readLimitedJson(request: NextRequest): Promise<unknown> {
  if (!request.body) {
    throw new LicenseCheckError('INVALID_REQUEST', 400, 'Send a valid JSON object.');
  }
  const reader = request.body.getReader();
  const chunks: Uint8Array[] = [];
  let size = 0;
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      size += value.byteLength;
      if (size > BODY_LIMIT) {
        await reader.cancel();
        throw new LicenseCheckError('INVALID_REQUEST', 400, 'The license check request is too large.');
      }
      chunks.push(value);
    }
  } finally {
    reader.releaseLock();
  }
  const bytes = new Uint8Array(size);
  let offset = 0;
  for (const chunk of chunks) {
    bytes.set(chunk, offset);
    offset += chunk.byteLength;
  }
  try {
    return JSON.parse(new TextDecoder('utf-8', { fatal: true }).decode(bytes));
  } catch {
    throw new LicenseCheckError('INVALID_REQUEST', 400, 'Send a valid JSON object.');
  }
}

async function withDeadline<T>(promise: Promise<T>, milliseconds: number): Promise<T> {
  let timer: NodeJS.Timeout | undefined;
  try {
    return await Promise.race([
      promise,
      new Promise<T>((_, reject) => {
        timer = setTimeout(() => reject(new Error('deadline')), milliseconds);
        timer.unref();
      }),
    ]);
  } finally {
    if (timer) clearTimeout(timer);
  }
}

export async function POST(request: NextRequest) {
  const authorization = request.headers.get('authorization') || '';
  const match = /^Bearer ([^\s]{1,4096})$/.exec(authorization);
  if (!match) return response(401, 'UNAUTHORIZED', 'A valid ModelGuard API key is required.');

  try {
    const apiKey = await withDeadline(prisma.apiKey.findUnique({ where: { key: match[1] } }), 3000);
    if (!apiKey) return response(401, 'UNAUTHORIZED', 'A valid ModelGuard API key is required.');
    await withDeadline(prisma.apiKey.update({
      where: { id: apiKey.id },
      data: { lastUsed: new Date() },
    }), 3000);
  } catch {
    return response(503, 'AUTH_SERVICE_UNAVAILABLE', 'License checker authentication is temporarily unavailable.');
  }

  try {
    const body = await readLimitedJson(request);
    const input = validateInput(body);
    const result = await runLicenseCheck(input);
    return NextResponse.json(result, { status: 200, headers: NO_STORE });
  } catch (error) {
    if (error instanceof LicenseCheckError) {
      return response(error.status, error.code, error.message);
    }
    return response(503, 'LICENSE_CHECK_UNAVAILABLE', 'The license checker is temporarily unavailable.');
  }
}
