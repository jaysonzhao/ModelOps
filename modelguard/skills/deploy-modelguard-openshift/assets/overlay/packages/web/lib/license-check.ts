import { execFile } from 'node:child_process';
import { createHash } from 'node:crypto';
import { mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import type { ScanResult, UseCase } from '@modelguard/shared';

const USE_CASES = new Set<UseCase>([
  'commercial', 'saas', 'medical', 'research', 'education', 'government',
]);
const MODEL_SOURCES = new Set([
  'huggingface', 'gguf_file', 'onnx_file', 'api_reference', 'docker_image',
  'ollama_config', 'llamacpp_config', 'vllm_config', 'code_import',
]);
const MAX_ISSUES = 100;
const MAX_OUTPUT_BYTES = 1024 * 1024;
const MAX_SAFE_INTEGER = Number.MAX_SAFE_INTEGER;
let runningScans = 0;

export type LicenseCheckInput = { model_id: string; use_case: UseCase; mau?: number };

export class LicenseCheckError extends Error {
  constructor(
    public readonly code: string,
    public readonly status: number,
    message: string,
  ) {
    super(message);
  }
}

function fail(code: string, status: number, message: string): never {
  throw new LicenseCheckError(code, status, message);
}

function record(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

function component(value: string, allowDotsAndDashes: boolean): boolean {
  const chars = allowDotsAndDashes ? /^[A-Za-z0-9_.-]+$/ : /^[A-Za-z0-9_-]+$/;
  return value.length <= 96 && /^[A-Za-z0-9_]/.test(value)
    && /[A-Za-z0-9_]$/.test(value) && chars.test(value);
}

export function validateInput(value: unknown): LicenseCheckInput {
  if (!record(value) || Object.keys(value).some(key => !['model_id', 'use_case', 'mau'].includes(key))) {
    fail('INVALID_REQUEST', 400, 'Send only a model ID, use case, and optional MAU.');
  }
  const modelId = value.model_id;
  if (typeof modelId !== 'string' || modelId.length > 193 || modelId.split('/').length !== 2) {
    fail('INVALID_REQUEST', 400, 'Enter a canonical organization/model ID.');
  }
  const [organization, model] = modelId.split('/');
  if (!component(organization, false) || !component(model, true)
    || modelId.includes('..') || modelId.includes('--') || model.toLowerCase().endsWith('.git')) {
    fail('INVALID_REQUEST', 400, 'Enter a canonical organization/model ID.');
  }
  if (typeof value.use_case !== 'string' || !USE_CASES.has(value.use_case as UseCase)) {
    fail('INVALID_REQUEST', 400, 'Choose a supported ModelGuard use case.');
  }
  const input: LicenseCheckInput = { model_id: modelId, use_case: value.use_case as UseCase };
  if (Object.prototype.hasOwnProperty.call(value, 'mau')) {
    if (typeof value.mau !== 'number' || !Number.isSafeInteger(value.mau)
      || value.mau < 0 || value.mau > MAX_SAFE_INTEGER) {
      fail('INVALID_REQUEST', 400, 'MAU must be a whole number from 0 through the safe integer limit.');
    }
    input.mau = value.mau;
  }
  return input;
}

function boundedString(value: unknown, max: number): value is string {
  return typeof value === 'string' && value.length > 0 && value.length <= max
    && !/[\u0000-\u0008\u000b\u000c\u000e-\u001f]/.test(value);
}

function safeRelativePath(value: unknown): value is string {
  return boundedString(value, 1024) && !path.isAbsolute(value)
    && !value.startsWith('\\') && !/^[A-Za-z]:[\\/]/.test(value)
    && !value.split(/[\\/]/).includes('..');
}

function validateScan(value: unknown, input: LicenseCheckInput, tempDirectory: string): ScanResult {
  if (!record(value) || !boundedString(value.timestamp, 64)
    || !Number.isFinite(Date.parse(value.timestamp))
    || value.directory !== tempDirectory || !record(value.config)
    || !Array.isArray(value.models) || value.models.length !== 1
    || !Array.isArray(value.issues) || value.issues.length > MAX_ISSUES
    || !record(value.summary)) {
    fail('INVALID_SCAN', 502, 'ModelGuard returned an incomplete scan report.');
  }
  const config = value.config;
  if (config.useCase !== input.use_case || config.outputFormat !== 'json'
    || config.failOn !== 'error' || config.directory !== tempDirectory
    || (Object.prototype.hasOwnProperty.call(input, 'mau') && config.mau !== input.mau)
    || (!Object.prototype.hasOwnProperty.call(input, 'mau') && Object.prototype.hasOwnProperty.call(config, 'mau'))) {
    fail('INVALID_SCAN', 502, 'ModelGuard returned a report for different check inputs.');
  }

  const model = value.models[0];
  if (!record(model) || model.id !== input.model_id || !boundedString(model.name, 512)
    || typeof model.source !== 'string' || !MODEL_SOURCES.has(model.source) || !safeRelativePath(model.filePath)
    || !['high', 'medium', 'low'].includes(String(model.confidence))
    || (model.resolvedLicense !== undefined && !boundedString(model.resolvedLicense, 256))
    || (model.line !== undefined && (!Number.isSafeInteger(model.line) || Number(model.line) < 1))) {
    fail('INVALID_SCAN', 502, 'ModelGuard returned an invalid model record.');
  }

  const errors = new Set<string>();
  const warnings = new Set<string>();
  for (const issue of value.issues) {
    if (!record(issue) || issue.modelId !== input.model_id
      || !['error', 'warning', 'info'].includes(String(issue.severity))
      || !boundedString(issue.modelName, 512) || !boundedString(issue.licenseId, 256)
      || !boundedString(issue.licenseName, 512) || !boundedString(issue.category, 256)
      || !boundedString(issue.message, 4096) || !boundedString(issue.recommendation, 4096)
      || !safeRelativePath(issue.filePath)
      || (issue.line !== undefined && (!Number.isSafeInteger(issue.line) || Number(issue.line) < 1))) {
      fail('INVALID_SCAN', 502, 'ModelGuard returned an invalid finding.');
    }
    if (issue.severity === 'error') errors.add(input.model_id);
    if (issue.severity === 'warning') warnings.add(input.model_id);
  }

  const summary = value.summary;
  const counts = [summary.totalModels, summary.compliant, summary.warnings, summary.violations];
  if (counts.some(count => !Number.isSafeInteger(count) || Number(count) < 0)) {
    fail('INVALID_SCAN', 502, 'ModelGuard returned invalid summary counts.');
  }
  const warningOnly = warnings.size && !errors.size ? 1 : 0;
  const expectedCounts = [1, 1 - errors.size - warningOnly, warningOnly, errors.size];
  if (counts.some((count, index) => count !== expectedCounts[index])) {
    fail('INVALID_SCAN', 502, 'ModelGuard returned inconsistent summary counts.');
  }

  return value as unknown as ScanResult;
}

function runCli(args: string[]): Promise<Buffer> {
  const cliPath = process.env.MODELGUARD_CLI_PATH || '/app/packages/cli/dist/index.js';
  if (!path.isAbsolute(cliPath)) {
    return Promise.reject(new LicenseCheckError('CLI_NOT_CONFIGURED', 503, 'License checker is not configured.'));
  }
  const env = {
    PATH: process.env.PATH || '/usr/bin:/bin',
    HOME: '/tmp',
    TMPDIR: '/tmp',
    NODE_ENV: 'production' as const,
    LANG: 'C.UTF-8',
  };
  return new Promise((resolve, reject) => {
    execFile(process.execPath, [cliPath, ...args], {
      cwd: '/app',
      env,
      timeout: 10_000,
      killSignal: 'SIGKILL',
      maxBuffer: MAX_OUTPUT_BYTES,
      encoding: 'buffer',
    }, (error, stdout) => {
      const output = Buffer.isBuffer(stdout) ? stdout : Buffer.from(stdout || '');
      if (!error) {
        resolve(output);
        return;
      }
      const code = (error as NodeJS.ErrnoException & { code?: string | number }).code;
      if (code === 1) {
        resolve(output);
        return;
      }
      if (error.killed || error.signal || code === 'ETIMEDOUT') {
        reject(new LicenseCheckError('SCAN_TIMEOUT', 504, 'The license check exceeded its time limit.'));
        return;
      }
      if (code === 'ERR_CHILD_PROCESS_STDIO_MAXBUFFER') {
        reject(new LicenseCheckError('SCAN_OUTPUT_LIMIT', 502, 'ModelGuard returned an oversized report.'));
        return;
      }
      reject(new LicenseCheckError('SCAN_FAILED', 502, 'ModelGuard could not complete this license check.'));
    });
  });
}

export async function runLicenseCheck(input: LicenseCheckInput) {
  if (runningScans >= 2) {
    fail('BUSY', 429, 'License checker is busy. Try again shortly.');
  }
  runningScans += 1;
  let directory: string | undefined;
  try {
    directory = await mkdtemp(path.join(tmpdir(), 'modelguard-preview-'));
    const modelFile = path.join(directory, 'model.py');
    const syntheticSource = `from transformers import AutoModel\nmodel = AutoModel.from_pretrained(${JSON.stringify(input.model_id)})\n`;
    await writeFile(modelFile, syntheticSource, { encoding: 'utf8', mode: 0o600 });

    const args = ['scan', directory, '--use-case', input.use_case, '--format', 'json', '--quiet', '--fail-on', 'error'];
    if (input.mau !== undefined) args.push('--mau', String(input.mau));
    const stdout = await runCli(args);
    if (stdout.length > MAX_OUTPUT_BYTES) {
      fail('SCAN_OUTPUT_LIMIT', 502, 'ModelGuard returned an oversized report.');
    }
    let nativeReport: unknown;
    try {
      nativeReport = JSON.parse(stdout.toString('utf8'));
    } catch {
      fail('INVALID_SCAN', 502, 'ModelGuard returned an unreadable scan report.');
    }
    if (!record(nativeReport)) {
      fail('INVALID_SCAN', 502, 'ModelGuard returned an unreadable scan report.');
    }
    const scan = validateScan(nativeReport, input, directory);
    scan.directory = 'modelguard-preview';
    scan.config.directory = 'modelguard-preview';
    const database = await readFile('/app/packages/shared/dist/licenses.json');
    return {
      status: 'completed' as const,
      scan,
      provenance: {
        mode: 'model-id-preview' as const,
        sourceRevision: process.env.MODELGUARD_UPSTREAM_REVISION || 'unknown',
        overlayRevision: process.env.MODELGUARD_OVERLAY_REVISION || 'unknown',
        licenseDatabaseSha256: createHash('sha256').update(database).digest('hex'),
      },
    };
  } catch (error) {
    if (error instanceof LicenseCheckError) throw error;
    fail('SCAN_FAILED', 503, 'The license checker could not complete the request.');
  } finally {
    if (directory) await rm(directory, { recursive: true, force: true }).catch(() => undefined);
    runningScans = Math.max(0, runningScans - 1);
  }
}
