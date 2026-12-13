// Vitest binding of the tracked audit register (docs/audits/2026-11-29/REGISTER.md).
// A registered case asserts the corrected behaviour with assertCorrected. While its
// entry is expected-failure (or requires-live-conformance) the case must fail with a
// DefectStillPresent that assertCorrected threw; if it passes, the run fails until the
// entry is flipped. Any other error is a real failure. A passing entry runs the case
// normally, and the case must call assertCorrected at least once with every call
// holding, so a check that asserts nothing, or swallows its own DefectStillPresent,
// fails. An entry's legacy_check (the legacy-bound check of a finding the redesign
// supersedes) always runs as a strict expected failure, whatever the entry's status,
// until the item that deletes its legacy code deletes it. Register a case only through
// registeredTest, at the top level of its file.
import { readFileSync } from 'node:fs';
import { dirname, relative, resolve } from 'node:path';
import { fileURLToPath } from 'node:url';
import { test } from 'vitest';

export type Entry = { id: string; status: string; test: string | null; legacy_check: string | null };
export type Role = 'test' | 'legacy';
export type Body = () => Promise<void> | void;
// How a registered case reaches Vitest: registeredTest passes Vitest's own test function.
export type Define = (title: string, run: () => Promise<void>, timeout?: number) => void;
type Tally = { held: number; failed: number };

// The register lives three directories above this helper (frontend/tests/register).
const ROOT = resolve(dirname(fileURLToPath(import.meta.url)), '../../..');
const REGISTER = JSON.parse(readFileSync(resolve(ROOT, 'docs/audits/2026-11-29/register.json'), 'utf8')) as { entries: Entry[] };
const EXPECTED = new Set(['expected-failure', 'requires-live-conformance']);
const PASSING = new Set(['passing', 'superseded-by-redesign']);
// A legacy check belongs to a superseded-by-redesign entry, or to one re-opened from it.
const LEGACY = new Set(['superseded-by-redesign', 'expected-failure', 'requires-live-conformance']);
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

function refuseStatus(id: string, status: string, role: Role): void {
  if (role === 'legacy' && !LEGACY.has(status)) throw new Error(`${id} has status ${status}, which cannot keep a legacy check (${RULES})`);
  if (role === 'test' && !EXPECTED.has(status) && !PASSING.has(status)) throw new Error(`${id} has status ${status}, which links no test (${RULES})`);
}

// Run one registered case body under its register status and role. It resolves only when
// the outcome meets the register's rules, and rejects with the reason otherwise.
export async function runRegistered(id: string, status: string, body: Body, role: Role = 'test'): Promise<void> {
  refuseStatus(id, status, role);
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
  if (role === 'legacy' || EXPECTED.has(status)) {
    if (!failure) {
      throw new Error(role === 'legacy'
        ? `XPASS(strict) ${id}: its legacy check no longer reproduces the defect; a superseded finding is never patched in legacy code, and the item that deletes that code deletes this check (${RULES})`
        : `XPASS(strict) ${id}: the registered defect no longer reproduces; set its register status to passing (${RULES})`);
    }
    if (!(failure.error instanceof DefectStillPresent)) throw failure.error;
    if (tally.failed === 0) throw new Error(`${id}: DefectStillPresent was thrown without a failing assertCorrected call; use assertCorrected for the corrected behaviour (${RULES})`);
    return;
  }
  if (failure) throw failure.error;
  if (tally.held === 0) throw new Error(`${id}: the case passed without calling assertCorrected; a passing check must assert the corrected behaviour (${RULES})`);
  if (tally.failed > 0) throw new Error(`${id}: ${tally.failed} assertCorrected call(s) reported the defect, but the case swallowed DefectStillPresent and passed (${RULES})`);
}

// Which link of its entry a registered case is (its test or its legacy check), and the
// status it runs under. Throws when the register links the case to no entry this way.
export function registeredRole(entries: readonly Entry[], reference: string, id: string): { status: string; role: Role } {
  const entry = entries.find(item => item.id === id);
  if (!entry) throw new Error(`Unknown audit finding ${id}`);
  const role: Role | null = entry.test !== null && entry.test === reference ? 'test'
    : entry.legacy_check !== null && entry.legacy_check === reference ? 'legacy' : null;
  if (role === null) {
    const links = [entry.test ?? '', entry.legacy_check ? `${entry.legacy_check} as its legacy check` : ''].filter(link => link);
    throw new Error(`${reference} claims ${id}, but the register links ${links.join(' and ') || 'no test'} to it`);
  }
  refuseStatus(id, entry.status, role);
  return { status: entry.status, role };
}

// The whole of registeredTest, with the register's entries and Vitest's test function passed in,
// so the binding's self-tests drive this same path against a made-up register: the case's
// reference, its role and status in the register, and its run under them. Registered cases
// call registeredTest, never this: the integrity tests find them by that call.
export function defineRegistered(entries: readonly Entry[], define: Define, moduleUrl: string, id: string, title: string, body: Body, timeout?: number): void {
  const reference = `${relative(ROOT, fileURLToPath(moduleUrl)).split('\\').join('/')}::${title}`;
  const { status, role } = registeredRole(entries, reference, id);
  define(title, () => runRegistered(id, status, body, role), timeout);
}

export function registeredTest(moduleUrl: string, id: string, title: string, body: Body, timeout?: number): void {
  defineRegistered(REGISTER.entries, test, moduleUrl, id, title, body, timeout);
}
