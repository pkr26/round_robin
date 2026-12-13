// Vitest binding of the tracked audit register (docs/audits/2026-11-29/REGISTER.md).
// A registered case asserts the corrected behaviour with assertCorrected. While its
// entry is expected-failure (or requires-live-conformance) the case must fail with a
// DefectStillPresent that assertCorrected threw; if it passes, the run fails until the
// entry is flipped. Any other error is a real failure. A passing entry runs the case
// normally, and the case must call assertCorrected at least once with every call
// holding, so a check that asserts nothing, or swallows its own DefectStillPresent,
// fails. Register a case only through registeredTest, at the top level of its file.
import { readFileSync } from 'node:fs';
import { dirname, relative, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { test } from 'vitest';

type Entry = { id: string; status: string; test: string | null };
type Tally = { held: number; failed: number };

// The register lives three directories above this helper (frontend/tests/register).
const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), '../../..');
const REGISTER = JSON.parse(readFileSync(resolve(ROOT, 'docs/audits/2026-11-29/register.json'), 'utf8')) as { entries: Entry[] };
const EXPECTED = new Set(['expected-failure', 'requires-live-conformance']);
const PASSING = new Set(['passing', 'superseded-by-redesign']);
const RULES = 'docs/audits/2026-11-29/REGISTER.md';

// The tally of the registered case whose body is running.
let active: Tally | null = null;

export class DefectStillPresent extends Error {
  constructor(message: string) {
    super(message);
    this.name = 'DefectStillPresent';
  }
}

export function assertCorrected(condition: unknown, message: string): void {
  const tally = active;
  if (!condition) {
    if (tally) tally.failed += 1;
    throw new DefectStillPresent(message);
  }
  if (tally) tally.held += 1;
}

// Run one registered case body under its register status. It resolves only when the
// outcome meets the register's rules, and rejects with the reason otherwise.
export async function runRegistered(id: string, status: string, body: () => Promise<void> | void): Promise<void> {
  if (!EXPECTED.has(status) && !PASSING.has(status)) throw new Error(`${id} has status ${status}, which links no test (${RULES})`);
  const tally: Tally = { held: 0, failed: 0 };
  const previous = active;
  active = tally;
  let failure: { error: unknown } | null = null;
  try {
    await body();
  } catch (error) {
    failure = { error };
  } finally {
    active = previous;
  }
  if (EXPECTED.has(status)) {
    if (!failure) throw new Error(`XPASS(strict) ${id}: the registered defect no longer reproduces; set its register status to passing (${RULES})`);
    if (!(failure.error instanceof DefectStillPresent)) throw failure.error;
    if (tally.failed === 0) throw new Error(`${id}: DefectStillPresent was thrown without a failing assertCorrected call; use assertCorrected for the corrected behaviour (${RULES})`);
    return;
  }
  if (failure) throw failure.error;
  if (tally.held === 0) throw new Error(`${id}: the case passed without calling assertCorrected; a passing check must assert the corrected behaviour (${RULES})`);
  if (tally.failed > 0) throw new Error(`${id}: ${tally.failed} assertCorrected call(s) reported the defect, but the case swallowed DefectStillPresent and passed (${RULES})`);
}

export function registeredTest(moduleUrl: string, id: string, title: string, body: () => Promise<void> | void, timeout?: number): void {
  const entry = REGISTER.entries.find(item => item.id === id);
  const reference = `${relative(ROOT, fileURLToPath(moduleUrl)).split('\\').join('/')}::${title}`;
  if (!entry) throw new Error(`Unknown audit finding ${id}`);
  if (entry.test !== reference) throw new Error(`${reference} claims ${id}, but the register links ${entry.test}`);
  if (!EXPECTED.has(entry.status) && !PASSING.has(entry.status)) throw new Error(`${id} has status ${entry.status}, which links no test`);
  test(title, () => runRegistered(id, entry.status, body), timeout);
}
