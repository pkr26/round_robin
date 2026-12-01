import { spawnSync } from 'node:child_process';
import { existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import { expect, test, type TestContext } from 'vitest';
import { recordAuditOutcome } from './audit-outcome';
import { detectsCoverageFault, type CoverageCaseFailure } from './audit-coverage-replay';


type CoverageFault = { target: string } & (
  { schema: string } | { from: string; to: string }
);

type CaseResult = CoverageCaseFailure & { status: string };
type CoverageResult = {
  numPassedTests: number;
  numFailedTests: number;
  testResults: { name: string; message: string; assertionResults: CaseResult[] }[];
};

const CHILD_TIMEOUT = 120_000;
const REPLAY_TIMEOUT = CHILD_TIMEOUT * 5 + 4_000;

function namePattern(names: string[]) {
  return `(?:${names.map(name => name.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')).join('|')})$`;
}

export function suiteDetectsFault(fault: CoverageFault, diagnostics: string[]) {
  const directory = mkdtempSync(join(process.cwd(), '.rr-test-coverage-'));
  const config = join(directory, 'vitest.config.mts');
  const report = join(directory, 'vitest-results.json');
  const injection = join(directory, 'fault-applied.txt');
  try {
    // The child runner receives a fault in its test-only transform. No source file is changed.
    writeFileSync(config, `
      import { writeFileSync } from 'node:fs';
      import parent from '../vitest.config.mts';
      const fault = ${JSON.stringify(fault)};
      const plugin = {
        name: 'audit-coverage-fault', enforce: 'pre',
        transform(source, id) {
          if (process.env.ROUND_ROBIN_AUDIT_INJECT_FAULT !== '1' || !id.split('?')[0].endsWith('/' + fault.target)) return;
          let modified;
          if ('schema' in fault) {
            const contract = JSON.parse(source);
            const schema = contract.components.schemas[fault.schema];
            schema.properties.audit_control_field = { type: 'string' };
            schema.required = [...schema.required ?? [], 'audit_control_field'];
            modified = JSON.stringify(contract);
          } else {
            if (source.split(fault.from).length !== 2) throw new Error('Fault target did not resolve uniquely: ' + fault.target);
            modified = source.replace(fault.from, fault.to);
          }
          writeFileSync(${JSON.stringify(injection)}, fault.target);
          return modified;
        },
      };
      export default { ...parent, plugins: [plugin, ...parent.plugins ?? []],
        test: { ...parent.test, fsModuleCache: false }, };
    `);
    const env = { ...process.env };
    delete env.VITEST_WORKER_ID;
    delete env.VITEST_POOL_ID;
    delete env.ROUND_ROBIN_SOURCE_COVERAGE;
    const run = (label: string, injectFault: boolean, names?: string[]) => {
      rmSync(report, { force: true });
      rmSync(injection, { force: true });
      const pattern = names ? ['--testNamePattern', namePattern(names)] : [];
      const result = spawnSync(process.execPath, [
        'node_modules/vitest/vitest.mjs', 'run', '--config', config, '--pool=threads', '--maxWorkers=1',
        '--reporter=json', `--outputFile=${report}`, 'tests/live-workspace.test.tsx', ...pattern,
      ], {
        env: { ...env, ROUND_ROBIN_AUDIT_INJECT_FAULT: injectFault ? '1' : '0' },
        encoding: 'utf8', timeout: CHILD_TIMEOUT, maxBuffer: 16 * 1024 * 1024,
      });
      diagnostics.push([
        `${label} (exit ${result.status}, signal ${result.signal ?? 'none'})`,
        result.error?.stack, result.stdout, result.stderr,
      ].filter(Boolean).join('\n'));
      const raw = existsSync(report) ? readFileSync(report, 'utf8') : undefined;
      let results: CoverageResult | undefined;
      if (raw) {
        try { results = JSON.parse(raw) as CoverageResult; }
        catch (error) {
          diagnostics.push(`${label} invalid JSON report:\n${raw}`);
          throw error;
        }
        for (const file of results?.testResults ?? []) {
          if (file.message) diagnostics.push(`${label} suite: ${file.name}\n${file.message}`);
          for (const item of file.assertionResults ?? []) {
            if (item.status === 'failed') diagnostics.push(`${label} case: ${item.fullName}\n${item.failureMessages.join('\n')}`);
          }
        }
      }
      if (result.error) throw result.error;
      expect(result.status).toBeOneOf([0, 1]);
      if (!results) throw new Error('Child Vitest did not write a report');
      expect(results.testResults).toHaveLength(1);
      const [file] = results.testResults;
      expect(file.name).toMatch(/live-workspace\.test\.tsx$/);
      expect(file.message, 'Child suite failed outside its test cases').toBe('');
      if (injectFault) expect(readFileSync(injection, 'utf8')).toBe(fault.target);
      else expect(existsSync(injection), 'The clean control loaded the injected fault').toBe(false);
      const completed = file.assertionResults.filter(item => item.status === 'passed' || item.status === 'failed');
      const failed = completed.filter(item => item.status === 'failed');
      expect(completed.length).toBeGreaterThan(0);
      expect(completed.length).toBe(results.numPassedTests + results.numFailedTests);
      expect(failed.length).toBe(results.numFailedTests);
      expect(result.status).toBe(failed.length ? 1 : 0);
      if (names) expect(completed.map(item => item.fullName).sort()).toEqual([...names].sort());
      for (const item of failed) expect(item.failureMessages.length).toBeGreaterThan(0);
      return failed;
    };

    return detectsCoverageFault(run);
  } finally {
    rmSync(directory, { recursive: true, force: true });
  }
}

function recordCoverageReplay(context: TestContext, findingId: string, fault: CoverageFault, shouldDetect = true) {
  const diagnostics: string[] = [];
  try {
    recordAuditOutcome(context, findingId, suiteDetectsFault(fault, diagnostics) === shouldDetect);
  } catch (error) {
    throw new Error(`${findingId} coverage replay failed: ${String(error)}\n\n${diagnostics.join('\n\n')}`, { cause: error });
  }
}

test('frontend-tests-1 detects a drifted production saved-report contract in the mounted suite', { timeout: REPLAY_TIMEOUT }, context => {
  recordCoverageReplay(context, 'frontend-tests-1', { target: 'contracts/application.openapi.json', schema: 'RuntimeDecisionReport' });
});

test('frontend-tests-4 detects a lost recommendation condition in the mounted suite', { timeout: REPLAY_TIMEOUT }, context => {
  recordCoverageReplay(context, 'frontend-tests-4', {
    target: 'frontend/app/live-workspace.tsx',
    from: '!!saved.recommendation?.conditions?.length && <div>', to: 'false && <div>',
  });
});

test('frontend-tests-8 detects a missing stale activity-page guard in the mounted suite', { timeout: REPLAY_TIMEOUT }, context => {
  recordCoverageReplay(context, 'frontend-tests-8', {
    target: 'frontend/app/live-workspace.tsx',
    from: 'if (cancelled) return;\n          if (!Array.isArray(page.items)', to: 'if (!Array.isArray(page.items)',
  });
});

test('frontend-tests-10 tolerates a modest change to the review polling cadence', { timeout: REPLAY_TIMEOUT }, context => {
  recordCoverageReplay(context, 'frontend-tests-10', {
    target: 'frontend/app/live-workspace.tsx',
    from: 'setTimeout(poll, 700)', to: 'setTimeout(poll, 800)',
  }, false);
});
