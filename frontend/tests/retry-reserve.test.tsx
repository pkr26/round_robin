import { beforeEach, expect, test, vi } from 'vitest';
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react';
import LiveWorkspace from '../app/live-workspace';
import * as api from '../app/api-client';
import fixture from './fixtures/runtime-snapshot.json';

vi.mock('../app/api-client', async original => ({
  ...await original<typeof import('../app/api-client')>(),
  readApi: vi.fn(), sendCommand: vi.fn(), refreshSession: vi.fn(),
  pendingCommand: vi.fn(), onAccessChange: vi.fn(),
}));

let model: any;
const expiry = '2026-12-05T20:30:00Z';

beforeEach(() => {
  vi.clearAllMocks();
  model = structuredClone(fixture);
  vi.mocked(api.refreshSession).mockResolvedValue({ owner_id: 'owner_test', profile: 'development', csrf_token: null });
  vi.mocked(api.pendingCommand).mockReturnValue(null);
  vi.mocked(api.onAccessChange).mockReturnValue(() => {});
  vi.mocked(api.readApi).mockImplementation(async path => {
    if (path === '/health') return { mode: 'simulated', paid_access_configured: false } as never;
    if (path === '/api/meetings') return { items: [structuredClone(model.meeting)], next_cursor: null } as never;
    if (path.endsWith('/snapshot')) return structuredClone(model.snapshot) as never;
    if (path.endsWith('/outcomes') || path.endsWith('/uploads')) return { items: [] } as never;
    return structuredClone(model.meeting) as never;
  });
  vi.mocked(api.sendCommand).mockImplementation(async () => {
    model.snapshot.retry_reserve = null;
    model.snapshot.retry_eligible = false;
    model.snapshot.retryable_stages = [];
    model.snapshot.run.version++;
    return structuredClone(model.snapshot.run) as never;
  });
});

async function mount() {
  sessionStorage.setItem('round-robin:current-local-comparison:v1', JSON.stringify({ meetingId: model.meeting.id, runId: model.snapshot.run.id }));
  await act(async () => { render(<LiveWorkspace />); });
  await screen.findByRole('tab', { name: 'Overview' });
}

test.each(['eligible', 'saved state fence', 'publication fence'])(
  'discloses amount and local deadline with a release action for %s', async state => {
    model.snapshot.retry_reserve = { amount_usd: '0.380001', expires_at: expiry, release_available: true };
    model.snapshot.retry_eligible = state === 'eligible';
    model.snapshot.retryable_stages = state === 'eligible' ? ['synthesis'] : [];
    model.snapshot.run.status = state === 'eligible' ? 'completed_with_limitations' : 'failed';
    model.snapshot.run.execution_mode = 'live';
    if (state === 'saved state fence') {
      model.snapshot.run.report_unavailable_reason = 'saved_state_integrity_failed';
      model.snapshot.report = null;
    }
    if (state === 'publication fence') model.snapshot.report = null;
    const version = model.snapshot.run.version;
    const savedReport = structuredClone(model.snapshot.report);
    await mount();
    const reserve = screen.getByRole('region', { name: 'Retry reserve' });
    expect(reserve).toHaveTextContent('$0.380001 is held as a final-stage retry reserve until');
    const time = reserve.querySelector('time')!;
    expect(time).toHaveAttribute('dateTime', expiry);
    expect(time).toHaveTextContent(new Intl.DateTimeFormat('en-US', { dateStyle: 'medium', timeStyle: 'long' }).format(new Date(expiry)));
    expect(reserve).toHaveTextContent('preserves the saved report and unresolved charges');
    expect(screen.queryByRole('button', { name: 'Retry synthesis' }) !== null).toBe(state === 'eligible');
    fireEvent.click(within(reserve).getByRole('button', { name: 'Discard remaining retry' }));
    await waitFor(() => expect(api.sendCommand).toHaveBeenCalledWith(`cancel:${model.snapshot.run.id}`, `/api/runs/${model.snapshot.run.id}/cancel`, { expected_run_version: version }));
    await waitFor(() => expect(screen.queryByRole('region', { name: 'Retry reserve' })).not.toBeInTheDocument());
    expect(model.snapshot.report).toEqual(savedReport);
    expect(api.sendCommand).toHaveBeenCalledTimes(1);
  },
);

test.each([undefined, null])('omitted or unverified reserve has no disclosure or release action (%s)', async reserve => {
  model.snapshot.retry_reserve = reserve;
  model.snapshot.retry_eligible = false;
  model.snapshot.retryable_stages = [];
  await mount();
  expect(screen.queryByRole('region', { name: 'Retry reserve' })).not.toBeInTheDocument();
  expect(screen.queryByRole('button', { name: 'Discard remaining retry' })).not.toBeInTheDocument();
  expect(api.sendCommand).not.toHaveBeenCalled();
});

test('release availability is controlled by the validated snapshot independently of Retry', async () => {
  model.snapshot.retry_reserve = { amount_usd: '0.38', expires_at: expiry, release_available: false };
  model.snapshot.retry_eligible = false;
  model.snapshot.retryable_stages = [];
  await mount();
  expect(screen.getByRole('region', { name: 'Retry reserve' })).toHaveTextContent('$0.38');
  expect(screen.queryByRole('button', { name: 'Discard remaining retry' })).not.toBeInTheDocument();
});
