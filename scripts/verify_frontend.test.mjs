import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import {
  copyFileSync, mkdirSync, mkdtempSync, readFileSync, realpathSync, rmSync, symlinkSync, writeFileSync,
} from 'node:fs';
import { createRequire } from 'node:module';
import vm from 'node:vm';
import { tmpdir } from 'node:os';
import { dirname, resolve } from 'node:path';
import { test } from 'node:test';
import { requireFrontendAuditCases } from './verify_frontend.mjs';


const root = resolve('example-workspace');
const path = 'frontend/tests/component.test.tsx';
const finding = {
  id: 'SESSION-UI01', verification: 'expected-failure', test: `${path}::SESSION-UI01`,
  test_cases: ['running control', 'finished control'],
};
const register = { findings: [finding] };
const evidence = (title, findingId = finding.id, observed = 'defect') => ({
  title, status: 'passed', failureMessages: [], meta: { roundRobinAudit: { findingId, observed } },
});
const running = evidence('running control');
const finished = evidence('finished control');

function report(...assertionResults) {
  return { testResults: [{ name: resolve(root, path), assertionResults }] };
}

test('counts each registered frontend case reporting its scoped defect', () => {
  assert.equal(requireFrontendAuditCases(root, register, report(running, finished)), 2);
});

test('cannot claim frontend verification when a registered case is missing, skipped or duplicated', () => {
  for (const result of [report(running), report(running, { ...finished, status: 'skipped' }),
    report(running, finished, finished)]) {
    assert.throws(() => requireFrontendAuditCases(root, register, result), /finished control/);
  }
});

test('only a successfully executed case observing the behavior for its own registration counts', () => {
  const statuses = ['passed', 'failed', 'skipped'];
  for (const [verification, expected, expectedCount] of [
    ['expected-failure', 'defect', 1], ['passing', 'restored', 0],
  ]) {
    const entry = { ...finding, verification, test_cases: ['running control'] };
    for (const findingId of [entry.id, 'SESSION-UI02']) {
      for (const observed of [undefined, 'defect', 'restored']) {
        for (const status of statuses) {
          const result = { title: 'running control', status, failureMessages: [], meta: observed && { roundRobinAudit: { findingId, observed } } };
          const run = () => requireFrontendAuditCases(root, { findings: [entry] }, report(result));
          if (findingId === entry.id && observed === expected && status === 'passed') {
            assert.equal(run(), expectedCount);
          } else {
            assert.throws(run, /running control/);
          }
        }
      }
    }
  }
});

test('requires a failure-free report even when a retry passed with the expected audit metadata', () => {
  for (const [verification, observed, count] of [
    ['expected-failure', 'defect', 1], ['passing', 'restored', 0],
  ]) {
    const title = 'running control';
    const cases = { findings: [{ ...finding, verification, test_cases: [title] }] };
    const passed = evidence(title, finding.id, observed);
    assert.equal(requireFrontendAuditCases(root, cases, report(passed)), count);
    for (const failureMessages of [
      ['AssertionError: first attempt failed after recording an observation'],
      ['Error: setup failed in an earlier attempt', 'Error: teardown also failed'],
      undefined,
      null,
    ]) {
      const retried = { ...passed, failureMessages };
      assert.throws(() => requireFrontendAuditCases(root, cases, report(retried)), /failure-free execution record: running control/);
    }
  }
});

test('a result cannot satisfy another selector or be counted in multiple findings', () => {
  for (const test of [
    `${path}::invented`, `${path}::${finding.id}::extra`, `frontend/tests/other.test.tsx::${finding.id}`,
  ]) {
    assert.throws(() => requireFrontendAuditCases(root, { findings: [{ ...finding, test }] }, report(running, finished)));
  }

  assert.throws(() => requireFrontendAuditCases(root, {
    findings: [{ ...finding, checks: [finding] }],
  }, report(running, finished)), /duplicated frontend test selector/);

  const other = { ...finding, id: 'SESSION-UI02', test: `${path}::SESSION-UI02` };
  for (const [first, second] of [[finding, other], [other, finding]]) {
    const results = first.test_cases.map(title => evidence(title, first.id));
    assert.throws(() => requireFrontendAuditCases(root, { findings: [first, second] }, report(...results)), /duplicated frontend case binding/);
  }
});

test('rejects a selector outside the supported backend and frontend runners', () => {
  for (const selector of ['README.md::invented', 'backend/tests/../../README.md::invented', 'frontend/tests/view.tsx::invented']) {
    const invalid = { findings: [{ ...finding, test: selector }] };
    assert.throws(() => requireFrontendAuditCases(root, invalid, report()), /registered test selector|registered test runner/);
  }
});


const workspaceRoot = resolve(import.meta.dirname, '..');
const localRequire = createRequire(resolve(workspaceRoot, 'frontend/package.json'));

test('the real Vitest retry report cannot certify an earlier failed observation', context => {
  const temporary = mkdtempSync(resolve(tmpdir(), 'round-robin-audit-retry-'));
  context.after(() => rmSync(temporary, { recursive: true, force: true }));
  const retryRoot = realpathSync(temporary);
  const frontend = resolve(retryRoot, 'frontend');
  const testPath = 'frontend/tests/audit-retry-control.test.ts';
  const registerPath = resolve(retryRoot, 'docs/audits/2026-11-29/register.json');
  const retryTitle = 'retried observation';
  const cleanTitle = 'clean observation';
  const id = 'retry-report-control';
  const entry = { id, verification: 'expected-failure', test: `${testPath}::${id}` };
  const vitestPackage = localRequire.resolve('vitest/package.json');
  const { bin } = JSON.parse(readFileSync(vitestPackage, 'utf8'));

  mkdirSync(resolve(frontend, 'node_modules'), { recursive: true });
  symlinkSync(dirname(vitestPackage), resolve(frontend, 'node_modules/vitest'), 'junction');
  mkdirSync(dirname(resolve(retryRoot, testPath)), { recursive: true });
  mkdirSync(dirname(registerPath), { recursive: true });
  writeFileSync(registerPath, JSON.stringify({ findings: [{ ...entry, test_cases: [retryTitle, cleanTitle] }] }));
  copyFileSync(resolve(workspaceRoot, 'frontend/tests/audit-outcome.ts'), resolve(frontend, 'tests/audit-outcome.ts'));
  writeFileSync(resolve(retryRoot, testPath), `
import { test } from 'vitest';
import { recordAuditOutcome } from './audit-outcome';

let attempts = 0;
test(${JSON.stringify(retryTitle)}, { retry: 1 }, context => {
  if (++attempts === 1) {
    recordAuditOutcome(context, ${JSON.stringify(id)}, false);
    throw new Error('Synthetic failure after recording the audit outcome');
  }
});
test(${JSON.stringify(cleanTitle)}, context => recordAuditOutcome(context, ${JSON.stringify(id)}, false));
`);

  const reportPath = resolve(retryRoot, 'vitest.json');
  const child = spawnSync(process.execPath, [
    resolve(dirname(vitestPackage), bin.vitest), 'run', '--pool=threads', '--maxWorkers=1',
    '--reporter=json', `--outputFile=${reportPath}`,
  ], { cwd: frontend, encoding: 'utf8', timeout: 30_000, killSignal: 'SIGKILL' });
  if (child.error) throw child.error;
  assert.equal(child.status, 0, `${child.stdout}\n${child.stderr}`);

  const actualReport = JSON.parse(readFileSync(reportPath, 'utf8'));
  const retried = actualReport.testResults[0].assertionResults.find(result => result.title === retryTitle);
  assert.equal(retried.status, 'passed');
  assert.deepEqual(retried.meta.roundRobinAudit, { findingId: id, observed: 'defect' });
  assert.match(retried.failureMessages[0], /Synthetic failure after recording the audit outcome/);
  const verify = title => requireFrontendAuditCases(retryRoot, {
    findings: [{ ...entry, test_cases: [title] }],
  }, actualReport);
  assert.equal(verify(cleanTitle), 1);
  assert.throws(() => verify(retryTitle), /failure-free execution record: retried observation/);
});

const ts = localRequire('typescript');
const expect = (actual, reason) => ({
  toBe(expected) { assert.equal(actual, expected, reason); },
  toEqual(expected) { assert.deepEqual(JSON.parse(JSON.stringify(actual)), JSON.parse(JSON.stringify(expected)), reason); },
  toBeUndefined() { assert.equal(actual, undefined, reason); },
  toHaveLength(expected) { assert.equal(actual.length, expected, reason); },
  toBeGreaterThan(expected) { assert.ok(actual > expected, reason); },
  toBeOneOf(expected) { assert.ok(expected.includes(actual), reason); },
  toMatch(expected) { assert.match(actual, expected, reason); },
});
function loadTS(path, replacements = {}) {
  const { outputText } = ts.transpileModule(readFileSync(resolve(workspaceRoot, path), 'utf8'), {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  });
  const exports = {};
  const sandbox = {
    exports, process: { ...process, cwd: () => resolve(workspaceRoot, 'frontend') },
    require: name => Object.hasOwn(replacements, name) ? replacements[name] : localRequire(name),
  };
  vm.runInNewContext(outputText, sandbox, { filename: path });
  return exports;
}
const replay = loadTS('frontend/tests/audit-coverage-replay.ts', { vitest: { expect } }).detectsCoverageFault;
const filename = 'frontend/tests/different-edge.test.tsx';
function outcomeHarness(findings) {
  const { recordAuditOutcome } = loadTS('frontend/tests/audit-outcome.ts', {
    'node:fs': { readFileSync: () => JSON.stringify({ findings }) },
    'node:path': { ...localRequire('node:path'), resolve: (...args) => resolve(workspaceRoot, 'frontend', ...args) },
  });
  const fresh = (finding = findings[0]) => ({ expect, task: {
    file: { filepath: resolve(workspaceRoot, filename) }, name: finding.test_cases[0], meta: {},
  } });
  return { recordAuditOutcome, fresh };
}

const failure = (name, detail, column = 3) => ({
  fullName: name,
  failureMessages: [`AssertionError: expected restored evidence\n${detail}\n    at assertEvidence (/mounted/live-workspace.test.tsx:901:${column})`],
});
function childHarness(mutate) {
  const files = new Map();
  let calls = 0;
  const fault = { target: 'frontend/app/live-workspace.tsx', from: 'a', to: 'b' };
  const fs = {
    mkdtempSync: () => '/tester/in-memory',
    writeFileSync: (path, value) => files.set(path, value),
    readFileSync: path => { if (!files.has(path)) throw new Error(`ENOENT ${path}`); return files.get(path); },
    existsSync: path => files.has(path),
    rmSync: path => files.delete(path),
  };
  const spawnSync = (_command, args, options) => {
    const injected = options.env.ROUND_ROBIN_AUDIT_INJECT_FAULT === '1';
    const names = ['one bound mounted case'];
    const failed = injected ? [failure(names[0], 'mock DOM')] : [];
    const assertions = names.map(name => failed[0] ? { ...failed[0], status: 'failed' } : {
      fullName: name, title: name, failureMessages: [], status: 'passed',
    });
    const report = { numFailedTests: failed.length, numPassedTests: assertions.length - failed.length,
      testResults: [{ name: '/mounted/live-workspace.test.tsx', message: '', assertionResults: assertions }] };
    const child = { status: failed.length ? 1 : 0, signal: null, stdout: '', stderr: '' };
    if (injected) files.set('/tester/in-memory/fault-applied.txt', fault.target);
    mutate?.({ report, child, injected, phase: calls++ });
    files.set('/tester/in-memory/vitest-results.json', JSON.stringify(report));
    return child;
  };
  const module = loadTS('frontend/tests/audit-coverage.test.ts', {
    'node:child_process': { spawnSync }, 'node:fs': fs,
    vitest: { expect, test: () => {} }, './audit-outcome': {},
    './audit-coverage-replay': { detectsCoverageFault: replay },
  });
  const diagnostics = [];
  return () => module.suiteDetectsFault(fault, diagnostics);
}

test('child runner accepts a stable injected failure with passing clean controls', () => {
  assert.equal(childHarness()(), true);
});

test('child runner rejects signals, timeout errors and inconsistent report counters', () => {
  for (const mutate of [
    ({ child }) => { child.status = null; child.signal = 'SIGKILL'; },
    ({ child }) => { child.error = new Error('child timeout'); },
    ({ report }) => { report.numFailedTests = 17; },
    ({ report }) => { report.testResults[0].message = 'load failed in setup'; },
    ({ report }) => { report.testResults[0].assertionResults[0].failureMessages = []; },
    ({ child }) => { child.status = 0; },
  ]) assert.throws(childHarness(mutate));
});

test('child runner rejects vanished selected test cases and suite identity substitution', () => {
  for (const mutate of [
    ({ report, phase }) => { if (phase) report.testResults[0].assertionResults[0].fullName = 'a different unbound case'; },
    ({ report }) => { report.testResults[0].name = '/mounted/foreign.test.tsx'; },
  ]) assert.throws(childHarness(mutate));
});

test('every shipped frontend registration can record exactly its own case and survive report verification', () => {
  const register = JSON.parse(readFileSync(resolve(workspaceRoot, 'docs/audits/2026-11-29/register.json'), 'utf8'));
  const { recordAuditOutcome, fresh } = outcomeHarness(register.findings);
  const files = new Map();
  let bound = 0;
  let expectedFailures = 0;
  for (const finding of register.findings.flatMap(item => [item, ...(item.checks ?? [])])) {
    if (!finding.test?.startsWith('frontend/tests/') || !['passing', 'expected-failure'].includes(finding.verification)) continue;
    const path = finding.test.split('::')[0];
    for (const title of finding.test_cases) {
      const context = fresh(finding);
      context.task.name = title;
      context.task.file.filepath = resolve(workspaceRoot, path);
      recordAuditOutcome(context, finding.id, finding.verification === 'passing');
      if (!files.has(path)) files.set(path, []);
      files.get(path).push({ title, status: 'passed', failureMessages: [], meta: context.task.meta });
      bound++;
      if (finding.verification === 'expected-failure') expectedFailures++;
    }
  }
  assert.ok(bound > 0);
  assert.equal(requireFrontendAuditCases(workspaceRoot, register, { testResults: [...files].map(([path, assertionResults]) => ({ name: resolve(workspaceRoot, path), assertionResults })) }), expectedFailures);
});
