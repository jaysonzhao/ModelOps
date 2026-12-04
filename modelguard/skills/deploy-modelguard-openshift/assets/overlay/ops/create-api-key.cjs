// Administrative alternative to Settings > API Keys. Use only for the requested owner.
// Redirect stdout to a private file; it contains the newly generated credential.
const { PrismaClient } = require('@prisma/client');
const { randomBytes } = require('node:crypto');
const [openshiftUid, name] = process.argv.slice(2);
if (!openshiftUid || !name) {
  console.error('Usage: node ops/create-api-key.cjs OPENSHIFT_USER_UID KEY_NAME');
  process.exit(2);
}
const prisma = new PrismaClient();
async function main() {
  const account = await prisma.account.findUnique({
    where: { provider_providerAccountId: { provider: 'openshift', providerAccountId: openshiftUid } },
  });
  if (!account) throw new Error('Owner must sign in with OpenShift once before creating a key');
  if (await prisma.apiKey.findFirst({ where: { userId: account.userId, name } })) {
    throw new Error('That key name already exists; reuse its saved Secret or choose a new name');
  }
  const key = `mg_${randomBytes(32).toString('hex')}`;
  await prisma.apiKey.create({ data: { key, name, userId: account.userId } });
  process.stdout.write(key);
}
main().catch(error => {
  console.error(error.message);
  process.exitCode = 1;
}).finally(() => prisma.$disconnect());
