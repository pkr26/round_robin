// Register checks for the live workspace (docs/audits/2026-11-29/REGISTER.md). The setup
// mirrors the November-17 session-audit probes (docs/evidence/session-audit-2026-11-17/root/
// frontend-audit.test.tsx) and the 2026-11-29 consent probe, over the suite's real snapshot.
// The self-tests of the Vitest binding (./register) follow the registered checks, at the end.
import { act, cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, expect, test, vi } from 'vitest';
import LiveWorkspace from '../../app/live-workspace';
import * as api from '../../app/api-client';
import fixture from '../fixtures/runtime-snapshot.json';
import { assertCorrected, DefectStillPresent, registeredTest, runRegistered } from './register';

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
// The Vitest binding fails closed. These self-tests exercise runRegistered directly, with the
// rules registeredTest applies. They share this file because `pnpm audit:full` runs Vitest with
// source coverage (ROUND_ROBIN_SOURCE_COVERAGE=1), and tests/setup.ts then fails any test file
// that loads no instrumented app source. These cases load none; this file loads the live workspace.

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
