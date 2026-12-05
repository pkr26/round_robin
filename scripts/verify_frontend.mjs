import { spawnSync } from 'node:child_process';
import { mkdtempSync, readFileSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join, relative, resolve, sep } from 'node:path';
import { fileURLToPath } from 'node:url';


const ROOT = fileURLToPath(new URL('../', import.meta.url));

export function requireFrontendAuditCases(root, register, report) {
  const files = new Map();
  for (const file of report.testResults) {
    const path = relative(root, resolve(root, file.name)).split(sep).join('/');
    files.set(path, [...(files.get(path) ?? []), ...file.assertionResults]);
  }

  let expectedFailures = 0;
  const findingIds = new Set();
  const claimedCases = new Set();
  const cases = register.findings.flatMap(finding => [finding, ...(finding.checks ?? [])]);
  for (const finding of cases) {
    if (finding.verification !== 'passing' && finding.verification !== 'expected-failure') continue;
    const test = finding.test ?? '';
    const separator = test.indexOf('::');
    const path = test.slice(0, separator);
    const selector = test.slice(separator + 2);
    if (separator < 0 || !selector || path.split('/').some(part => !part || part === '.' || part === '..')) {
      throw new Error(`Invalid registered test selector: ${finding.id}`);
    }
    if (/^backend\/tests\/.+\.py$/.test(path)) continue;
    if (!/^frontend\/tests\/.+\.test\.tsx?$/.test(path)) {
      throw new Error(`Unsupported registered test runner: ${finding.id}`);
    }
    if (selector !== finding.id || findingIds.has(finding.id)) {
      throw new Error(`Unbound or duplicated frontend test selector: ${test}`);
    }
    findingIds.add(finding.id);
    if (!Array.isArray(finding.test_cases) || finding.test_cases.length === 0) {
      throw new Error(`Registered finding has no frontend cases: ${finding.id}`);
    }

    const expected = finding.verification === 'passing' ? 'restored' : 'defect';
    const results = files.get(path) ?? [];
    for (const title of finding.test_cases) {
      const key = `${path}::${title}`;
      if (typeof title !== 'string' || !title || claimedCases.has(key)) {
        throw new Error(`Invalid or duplicated frontend case binding: ${key}`);
      }
      claimedCases.add(key);
      const matches = results.filter(result => result.title === title);
      const [result] = matches;
      if (matches.length !== 1 || result.status !== 'passed') {
        throw new Error(`Registered frontend case missing, duplicated or unsuccessful: ${title}`);
      }
      // Vitest can retain audit metadata and errors from an earlier failed attempt.
      if (!Array.isArray(result.failureMessages) || result.failureMessages.length !== 0) {
        throw new Error(`Registered frontend case lacks a failure-free execution record: ${title}`);
      }
      const observation = result.meta?.roundRobinAudit;
      if (observation?.findingId !== finding.id || observation.observed !== expected) {
        throw new Error(`Registered case has no ${expected} outcome for ${finding.id}: ${title}`);
      }
      if (expected === 'defect') expectedFailures++;
    }
  }
  return expectedFailures;
}

function main() {
  const temporary = mkdtempSync(join(tmpdir(), 'round-robin-frontend-'));
  try {
    const reportPath = join(temporary, 'vitest.json');
    const result = spawnSync('pnpm', [
      '--filter', '@round-robin/web', 'run', 'test', '--reporter=default', '--reporter=json',
      `--outputFile=${reportPath}`,
    ], { cwd: ROOT, stdio: 'inherit' });
    if (result.error) throw result.error;
    if (result.status !== 0) return result.status ?? 1;

    const register = JSON.parse(readFileSync(join(ROOT, 'docs/audits/2026-11-29/register.json'), 'utf8'));
    const report = JSON.parse(readFileSync(reportPath, 'utf8'));
    const count = requireFrontendAuditCases(ROOT, register, report);
    console.log(`Registered frontend expected failures: ${count}`);
    return 0;
  } finally {
    rmSync(temporary, { recursive: true, force: true });
  }
}

if (import.meta.main) process.exitCode = main();
