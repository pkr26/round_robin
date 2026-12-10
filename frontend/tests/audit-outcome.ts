import { readFileSync } from 'node:fs';
import { relative, resolve, sep } from 'node:path';
import type { TestContext } from 'vitest';

type AuditCase = {
  id: string;
  verification: string;
  test?: string;
  test_cases?: string[];
  checks?: AuditCase[];
};
type AuditObservation = { findingId: string; observed: 'defect' | 'restored' };

// The workspace runs Vitest inside the frontend package.
const root = resolve('..');
const registerPath = resolve(root, 'docs/audits/2026-11-29/register.json');

export function recordAuditOutcome({ expect, task }: TestContext, findingId: string, restored: boolean) {
  const { findings } = JSON.parse(readFileSync(registerPath, 'utf8')) as { findings: AuditCase[] };
  const path = relative(root, task.file.filepath).split(sep).join('/');
  const cases = findings.flatMap(finding => [finding, ...(finding.checks ?? [])]);
  const matches = cases.filter(finding => finding.id === findingId);
  const [finding] = matches;
  if (matches.length !== 1 || finding.test !== `${path}::${findingId}` || !finding.test_cases?.includes(task.name)) {
    throw new Error(`No unique audit registration for ${findingId}: ${path}::${task.name}`);
  }
  if (finding.verification !== 'expected-failure' && finding.verification !== 'passing') {
    throw new Error(`Audit case ${findingId} has no executable verification state`);
  }
  if (task.fails) throw new Error(`Audit case ${findingId} cannot use Vitest's broad expected failure`);

  // Only the scenario's observed behavior is eligible for expected failure.
  // Setup, actions, scope assertions and teardown retain their normal failures.
  const observed = restored ? 'restored' : 'defect';
  const expected = finding.verification === 'passing' ? 'restored' : 'defect';
  const reason = expected === 'restored' ? 'still reproduces' : 'unexpectedly passed';
  expect(observed, `${findingId} ${reason}`).toBe(expected);

  const meta: typeof task.meta & { roundRobinAudit?: AuditObservation } = task.meta;
  expect(meta.roundRobinAudit, `Duplicate audit observation for ${findingId}`).toBeUndefined();
  meta.roundRobinAudit = { findingId, observed };
}
