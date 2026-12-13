// Register checks for the live workspace (docs/audits/2026-11-29/REGISTER.md). The setup
// mirrors the November-17 session-audit probes (docs/evidence/session-audit-2026-11-17/root/
// frontend-audit.test.tsx) and the 2026-11-29 consent probe, over the suite's real snapshot.
// The self-tests of the Vitest binding (./register) follow the registered checks, at the end.
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, expect, test, vi } from 'vitest';
import LiveWorkspace from '../../app/live-workspace';
import * as api from '../../app/api-client';
import fixture from '../fixtures/runtime-snapshot.json';
import { assertCorrected, DefectStillPresent, defineRegistered, registeredRole, registeredTest, runRegistered, type Body, type Entry } from './register';

vi.mock('../../app/api-client', async original => ({
  ...await original<typeof import('../../app/api-client')>(),
  readApi: vi.fn(), sendCommand: vi.fn(), refreshSession: vi.fn(), pendingCommand: vi.fn(),
  reconcileCommand: vi.fn(), retryPendingCommand: vi.fn(), abandonPendingCommand: vi.fn(), downloadSavedExport: vi.fn(),
  uploadTextFile: vi.fn(), signOut: vi.fn(), onAccessChange: vi.fn(),
}));

const key = 'round-robin:current-local-comparison:v1';
const copy = <T,>(value: T): T => structuredClone(value);
let model: any, quote: any, uploads: any[];
let readOverride: ((path: string) => unknown) | undefined;

beforeEach(() => {
  vi.spyOn(window, 'confirm').mockReturnValue(true);
  vi.clearAllMocks(); model = copy(fixture); uploads = []; readOverride = undefined;
  quote = { id: 'preflight_synthetic', draft_revision: 1, expires_at: '2099-01-01T00:00:00Z', recipients: ['openai', 'anthropic', 'google'], mode: 'simulated', configuration: {}, protocol: 'independent_review', limits: { max_requests: 24 }, approved_public_terms: [], warnings: [], blockers: [], paid_access_enabled: false, parent_run_id: null, parent_replacement: null, reuse_manifest: [] };
  vi.mocked(api.refreshSession).mockResolvedValue({ owner_id: 'owner_test', profile: 'development', csrf_token: null });
  vi.mocked(api.onAccessChange).mockImplementation(() => () => {});
  vi.mocked(api.pendingCommand).mockImplementation(() => null);
  vi.mocked(api.readApi).mockImplementation(async (path: string) => {
    const override = readOverride?.(path);
    if (override !== undefined) return await override as never;
    if (path === '/health') return { mode: 'simulated', paid_access_configured: false } as never;
    if (path === '/api/meetings') return { items: [copy(model.meeting)], next_cursor: null } as never;
    if (path.includes('/snapshot')) return copy(model.snapshot) as never;
    if (path.endsWith('/outcomes')) return { items: [] } as never;
    if (path.endsWith('/uploads')) return { items: copy(uploads) } as never;
    if (path.includes('/calculations/')) return copy(model.snapshot.report.calculations[0]) as never;
    if (path.includes('/sources/')) return copy(model.snapshot.evidence[0]) as never;
    if (path.includes('/sources')) return { items: copy(model.snapshot.evidence), next_cursor: null } as never;
    if (path.endsWith('/claims')) return { items: [] } as never;
    return copy(model.meeting) as never;
  });
  vi.mocked(api.sendCommand).mockImplementation(async (_intent, path, body) => {
    if (path.endsWith('/preflight')) return copy(quote) as never;
    if (path.endsWith('/draft')) { model.meeting.draft = copy((body as { brief: unknown }).brief); model.meeting.draft_revision++; return { brief: copy(model.meeting.draft), revision: model.meeting.draft_revision, meeting_id: model.meeting.id } as never; }
    return copy(model.snapshot.run) as never;
  });
  vi.mocked(api.downloadSavedExport).mockResolvedValue(undefined);
  vi.mocked(api.signOut).mockResolvedValue(undefined);
  Object.defineProperty(HTMLDialogElement.prototype, 'showModal', { configurable: true, value: function (this: HTMLDialogElement) { this.setAttribute('open', ''); } });
  Object.defineProperty(HTMLDialogElement.prototype, 'close', { configurable: true, value: function (this: HTMLDialogElement) { this.removeAttribute('open'); this.dispatchEvent(new Event('close')); } });
});

const settle = async () => { await act(async () => { await new Promise(resolve => setTimeout(resolve, 50)); }); };

function failHistoryPages() {
  model.snapshot.events = Array.from({ length: 100 }, (_, index) => ({ ...model.snapshot.events[0], sequence: index + 1, run_id: model.snapshot.run.id }));
  model.snapshot.event_cutoff = 101;
  model.snapshot.next_event_cursor = 100;
  readOverride = path => path.includes('/events?') ? Promise.reject(new Error('Synthetic event page outage')) : undefined;
}

async function openRun() {
  sessionStorage.setItem(key, JSON.stringify({ meetingId: model.meeting.id, runId: model.snapshot.run.id }));
  render(<LiveWorkspace />);
  await waitFor(() => expect(api.readApi).toHaveBeenCalledWith(`/api/runs/${model.snapshot.run.id}/snapshot`));
  await waitFor(() => expect(vi.mocked(api.readApi).mock.calls.some(([path]) => String(path).includes('/events?'))).toBe(true));
  await settle();
}

registeredTest(import.meta.url, 'SESSION-UI01', 'a failed history page keeps Stop and the saved exports available', async () => {
  model.snapshot.run.status = 'running';
  model.snapshot.report = null;
  failHistoryPages();
  await openRun();
  const stop = screen.queryByRole('button', { name: 'Stop review' }) !== null;
  cleanup();
  sessionStorage.clear();
  model = copy(fixture);
  failHistoryPages();
  await openRun();
  const exports = screen.queryByRole('button', { name: 'Export JSON' }) !== null;
  assertCorrected(stop, 'An activity-page outage on first load hides Stop review while authorized work continues');
  assertCorrected(exports, 'An activity-page outage on first load hides an already completed report and its exports');
});

registeredTest(import.meta.url, 'SESSION-UI02', 'a transient assessment read failure keeps the attestation workflow recoverable', async () => {
  model.snapshot.report.simulated = false;
  readOverride = path => path.endsWith('/assessments') ? Promise.reject(new Error('Synthetic assessment outage')) : undefined;
  sessionStorage.setItem(key, JSON.stringify({ meetingId: model.meeting.id, runId: model.snapshot.run.id }));
  render(<LiveWorkspace />);
  await screen.findByRole('button', { name: 'Export JSON' });
  await waitFor(() => expect(api.readApi).toHaveBeenCalledWith(`/api/runs/${model.snapshot.run.id}/assessments`));
  fireEvent.click(screen.getByRole('tab', { name: 'Evidence' }));
  const shown = screen.queryByText('Record your evidence check') !== null || screen.queryAllByRole('alert').some(item => /assessment|attestation|evidence check/i.test(item.textContent ?? ''));
  fireEvent.click(screen.getByRole('tab', { name: 'Overview' }));
  fireEvent.click(screen.getByRole('tab', { name: 'Evidence' }));
  await settle();
  const retried = vi.mocked(api.readApi).mock.calls.filter(([path]) => String(path).endsWith('/assessments')).length > 1;
  assertCorrected(shown || retried, 'A transient assessment read failure silently removes the attestation workflow, with no error and no retry');
});

registeredTest(import.meta.url, 'prior-audit-recheck-a-4', 'the live consent screen lists every file and search recipient', async () => {
  const filename = 'northline-quote-NQ-7781.txt';
  const upload = { id: 'upload_645577ba98c24238ac2a8f602cfa0af8', meeting_id: model.meeting.id, status: 'ready', filename, sha256: 'f3c4d2c8618b11e74de08af9beb017eb81ac1173f385bc6756290da8c8ec664f', byte_size: 329, recipients: ['openai', 'anthropic', 'google'] };
  uploads = [upload];
  model.meeting.runs = [];
  model.meeting.draft = { ...model.meeting.draft, selected_attachment_ids: [upload.id], public_research_terms: [{ id: 'term_lead_time', text: 'label printer lead time' }] };
  quote = { ...quote, mode: 'live', paid_access_enabled: true, approved_public_terms: [{ id: 'term_lead_time', text: 'label printer lead time' }],
    input_manifest: [{ id: upload.id, sha256: upload.sha256, recipients: upload.recipients, byte_size: upload.byte_size }],
    public_research: { recipient: 'Brave Search', approved_public_region: 'Phoenix Arizona', enabled: true, query_templates: ['comparison_v1', 'costs_v1', 'counterevidence_v1'] } };
  readOverride = path => path === '/health' ? { mode: 'live', paid_access_configured: true } : undefined;
  sessionStorage.setItem(key, JSON.stringify({ meetingId: model.meeting.id, runId: null }));
  render(<LiveWorkspace />);
  await screen.findByText(`Saved revision ${model.meeting.draft_revision}`);
  fireEvent.change(screen.getByLabelText('Review execution', { exact: true }), { target: { value: 'live' } });
  fireEvent.click(screen.getByRole('button', { name: 'Review preflight' }));
  await screen.findByRole('heading', { name: 'Check the recipients, input and allowance.' });
  const panel = document.querySelector('.live-preflight')?.textContent ?? '';
  assertCorrected(panel.includes(filename), 'At the moment of consent the live confirmation names no attached file');
  assertCorrected(panel.includes('Brave Search'), 'At the moment of consent the live confirmation names no public search recipient');
});

// ---------------------------------------------------------------------------
// The Vitest binding fails closed. These self-tests exercise runRegistered and registeredRole
// directly, and registeredTest's own path (defineRegistered) against a made-up register. They share
// this file because `pnpm audit:full` runs Vitest with source coverage (ROUND_ROBIN_SOURCE_COVERAGE=1),
// and tests/setup.ts then fails any test file that loads no instrumented app source. These cases
// load none; this file loads the live workspace.

const holds = () => { assertCorrected(true, 'the corrected behaviour holds'); };
const reproduces = () => { assertCorrected(false, 'the defect still reproduces'); };

test('an expected failure counts only when assertCorrected reports the defect', async () => {
  await expect(runRegistered('alpha-finding-1', 'expected-failure', reproduces)).resolves.toBeUndefined();
  await expect(runRegistered('alpha-finding-1', 'requires-live-conformance', reproduces)).resolves.toBeUndefined();
});

test('a strict expected failure that passes fails the run', async () => {
  await expect(runRegistered('alpha-finding-1', 'expected-failure', holds)).rejects.toThrow(/XPASS\(strict\) alpha-finding-1/);
});

test('an expected failure that fails for another reason is a real failure', async () => {
  await expect(runRegistered('alpha-finding-1', 'expected-failure', () => { throw new TypeError('setup broke'); })).rejects.toThrow('setup broke');
});

test('a DefectStillPresent thrown without assertCorrected does not count as the expected failure', async () => {
  await expect(runRegistered('alpha-finding-1', 'expected-failure', () => { throw new DefectStillPresent('bypassed'); }))
    .rejects.toThrow(/without a failing assertCorrected call/);
});

test('a passing case passes only when it asserts the corrected behaviour', async () => {
  await expect(runRegistered('beta-finding-2', 'passing', holds)).resolves.toBeUndefined();
  await expect(runRegistered('beta-finding-2', 'superseded-by-redesign', holds)).resolves.toBeUndefined();
  await expect(runRegistered('beta-finding-2', 'passing', () => {})).rejects.toThrow(/passed without calling assertCorrected/);
});

test('a passing case that regresses fails with DefectStillPresent', async () => {
  await expect(runRegistered('beta-finding-2', 'passing', reproduces)).rejects.toBeInstanceOf(DefectStillPresent);
});

test('a passing case may not swallow its own corrected-behaviour assertion', async () => {
  const swallows = () => {
    try { reproduces(); } catch { /* hidden regression */ }
    holds();
  };
  await expect(runRegistered('beta-finding-2', 'passing', swallows)).rejects.toThrow(/swallowed DefectStillPresent/);
});

test('a status that links no test runs nothing', async () => {
  let ran = false;
  await expect(runRegistered('gamma-finding-3', 'needs-port', () => { ran = true; })).rejects.toThrow(/links no test/);
  expect(ran).toBe(false);
});

test('assertCorrected outside a registered case still throws', () => {
  expect(reproduces).toThrow(DefectStillPresent);
  expect(holds).not.toThrow();
});

test('registeredTest refuses an unknown finding or a case the register does not link', () => {
  expect(() => registeredTest(import.meta.url, 'bogus-finding-9', 'anything', holds)).toThrow(/Unknown audit finding bogus-finding-9/);
  expect(() => registeredTest(import.meta.url, 'SESSION-UI01', 'a different title', holds)).toThrow(/claims SESSION-UI01, but the register links/);
});

// Legacy checks (schema version 2): the legacy-bound check of a superseded finding runs as a
// strict expected failure whatever its entry's status, until its legacy code is deleted.
const superseded: Entry = {
  id: 'alpha-finding-1', status: 'superseded-by-redesign',
  test: 'frontend/tests/register/sample.test.tsx::the council path corrects alpha',
  legacy_check: 'frontend/tests/register/sample.test.tsx::the legacy path still has alpha',
};

test('a legacy check counts only while it still reproduces, whatever its entry status', async () => {
  await expect(runRegistered('alpha-finding-1', 'superseded-by-redesign', reproduces, 'legacy')).resolves.toBeUndefined();
  await expect(runRegistered('alpha-finding-1', 'expected-failure', reproduces, 'legacy')).resolves.toBeUndefined();
});

test('a legacy check that passes fails the run', async () => {
  await expect(runRegistered('alpha-finding-1', 'superseded-by-redesign', holds, 'legacy')).rejects.toThrow(/XPASS\(strict\) alpha-finding-1: its legacy check/);
});

test('a legacy check that fails for another reason, or without assertCorrected, is a real failure', async () => {
  await expect(runRegistered('alpha-finding-1', 'superseded-by-redesign', () => { throw new TypeError('legacy setup broke'); }, 'legacy')).rejects.toThrow('legacy setup broke');
  await expect(runRegistered('alpha-finding-1', 'superseded-by-redesign', () => { throw new DefectStillPresent('bypassed'); }, 'legacy'))
    .rejects.toThrow(/without a failing assertCorrected call/);
});

test('an entry that is neither superseded nor re-opened keeps no legacy check', async () => {
  let ran = false;
  await expect(runRegistered('alpha-finding-1', 'passing', () => { ran = true; }, 'legacy')).rejects.toThrow(/cannot keep a legacy check/);
  expect(ran).toBe(false);
});

test('registeredRole resolves a case to its entry test or its legacy check, and refuses anything else', () => {
  expect(registeredRole([superseded], superseded.test!, superseded.id)).toEqual({ status: 'superseded-by-redesign', role: 'test' });
  expect(registeredRole([superseded], superseded.legacy_check!, superseded.id)).toEqual({ status: 'superseded-by-redesign', role: 'legacy' });
  expect(() => registeredRole([superseded], 'frontend/tests/register/sample.test.tsx::another case', superseded.id))
    .toThrow(/claims alpha-finding-1, but the register links .* as its legacy check/);
  expect(() => registeredRole([{ ...superseded, legacy_check: null }], superseded.legacy_check!, superseded.id)).toThrow(/claims alpha-finding-1/);
  expect(() => registeredRole([{ ...superseded, status: 'removed-with-subsystem' }], superseded.legacy_check!, superseded.id)).toThrow(/cannot keep a legacy check/);
});

// registeredTest's own path (defineRegistered), driven with a made-up register whose superseded
// entry links two cases of this file: its new-path test and its legacy check. Each case is captured
// instead of being handed to Vitest, so a case that must fail the run is run here and its rejection
// checked; registeredTest hands Vitest's test exactly this run, so a real run fails the same way.
const here = (title: string) => `frontend/tests/register/live-workspace.test.tsx::${title}`;
const NEW_PATH = 'the council path corrects alpha';
const LEGACY_PATH = 'the legacy path still has alpha';
const madeUp: Entry = { id: 'alpha-finding-1', status: 'superseded-by-redesign', test: here(NEW_PATH), legacy_check: here(LEGACY_PATH) };

function definedCase(entries: readonly Entry[], title: string, body: Body): () => Promise<void> {
  const cases: { title: string; run: () => Promise<void>; timeout?: number }[] = [];
  defineRegistered(entries, (name, run, timeout) => { cases.push({ title: name, run, timeout }); }, import.meta.url, 'alpha-finding-1', title, body, 4321);
  expect(cases.map(item => [item.title, item.timeout])).toEqual([[title, 4321]]);
  return cases[0].run;
}

test("registeredTest's path (defineRegistered) runs a legacy check as a strict expected failure, so one that passes fails", async () => {
  await expect(definedCase([madeUp], LEGACY_PATH, reproduces)()).resolves.toBeUndefined();
  await expect(definedCase([madeUp], LEGACY_PATH, holds)()).rejects.toThrow(/XPASS\(strict\) alpha-finding-1: its legacy check no longer reproduces/);
  await expect(definedCase([{ ...madeUp, status: 'expected-failure' }], LEGACY_PATH, holds)()).rejects.toThrow(/XPASS\(strict\) alpha-finding-1: its legacy check/);
  await expect(definedCase([madeUp], LEGACY_PATH, () => { throw new TypeError('legacy setup broke'); })()).rejects.toThrow('legacy setup broke');
  await expect(definedCase([madeUp], LEGACY_PATH, () => { throw new DefectStillPresent('bypassed'); })()).rejects.toThrow(/without a failing assertCorrected call/);
});

test("registeredTest's path (defineRegistered) runs the same entry's new-path test as a plain test that must pass", async () => {
  await expect(definedCase([madeUp], NEW_PATH, holds)()).resolves.toBeUndefined();
  await expect(definedCase([madeUp], NEW_PATH, reproduces)()).rejects.toBeInstanceOf(DefectStillPresent);
  await expect(definedCase([madeUp], NEW_PATH, () => {})()).rejects.toThrow(/passed without calling assertCorrected/);
});

test("registeredTest's path (defineRegistered) refuses a case its register links neither way, before defining it", () => {
  expect(() => definedCase([madeUp], 'another case', holds)).toThrow(/live-workspace\.test\.tsx::another case claims alpha-finding-1/);
  expect(() => definedCase([{ ...madeUp, legacy_check: null }], LEGACY_PATH, holds)).toThrow(/claims alpha-finding-1/);
  expect(() => definedCase([{ ...madeUp, test: null, legacy_check: null, status: 'needs-port' }], NEW_PATH, holds)).toThrow(/the register links no test to it/);
  expect(() => definedCase([{ ...madeUp, status: 'removed-with-subsystem' }], LEGACY_PATH, holds)).toThrow(/cannot keep a legacy check/);
});
