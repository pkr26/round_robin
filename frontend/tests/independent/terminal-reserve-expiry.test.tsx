import { expect, test, vi } from 'vitest';
import { act, render, screen } from '@testing-library/react';
import LiveWorkspace from '../../app/live-workspace';
import * as api from '../../app/api-client';
import fixture from '../fixtures/runtime-snapshot.json';
vi.mock('../../app/api-client', async original => ({
  ...await original<typeof import('../../app/api-client')>(),
  readApi: vi.fn(), sendCommand: vi.fn(), refreshSession: vi.fn(),
  pendingCommand: vi.fn(), onAccessChange: vi.fn(),
}));

test('an open terminal view refreshes Retry and reserve after server cleanup at its deadline', async () => {
  vi.useFakeTimers();
  const expires = Date.parse('2026-12-06T20:30:00Z');
  vi.setSystemTime(expires - 1000);
  const model = structuredClone(fixture) as any;
  model.snapshot.run.status = 'completed_with_limitations';
  model.snapshot.run.execution_mode = 'live';
  model.snapshot.retry_eligible = true;
  model.snapshot.retryable_stages = ['synthesis'];
  model.snapshot.retry_reserve = { amount_usd: '0.38', expires_at: new Date(expires).toISOString(), release_available: true };
  vi.mocked(api.refreshSession).mockResolvedValue({ owner_id: 'owner_test', profile: 'development', csrf_token: null });
  vi.mocked(api.pendingCommand).mockReturnValue(null);
  vi.mocked(api.onAccessChange).mockReturnValue(() => {});
  vi.mocked(api.readApi).mockImplementation(async path => {
    if (path === '/health') return { mode: 'simulated', paid_access_configured: false } as never;
    if (path === '/api/meetings') return { items: [structuredClone(model.meeting)], next_cursor: null } as never;
    if (path.endsWith('/snapshot')) {
      const snapshot = structuredClone(model.snapshot);
      if (Date.now() >= expires + 60_000) {
        snapshot.retry_eligible = false;
        snapshot.retryable_stages = [];
        snapshot.retry_reserve = null;
      }
      return snapshot as never;
    }
    if (path.endsWith('/outcomes') || path.endsWith('/uploads')) return { items: [] } as never;
    return structuredClone(model.meeting) as never;
  });
  sessionStorage.setItem('round-robin:current-local-comparison:v1', JSON.stringify({ meetingId: model.meeting.id, runId: model.snapshot.run.id }));
  await act(async () => { render(<LiveWorkspace />); });
  expect(screen.getByRole('button', { name: 'Retry synthesis' })).toBeInTheDocument();
  expect(screen.getByRole('region', { name: 'Retry reserve' })).toHaveTextContent('$0.38 is held');
  await act(async () => { await vi.advanceTimersByTimeAsync(121_000); });
  const reads = vi.mocked(api.readApi).mock.calls.filter(([path]) => path.endsWith('/snapshot')).length;
  console.log('INDEPENDENT_EXPIRY', JSON.stringify({ snapshotReads: reads, retryStillOffered: !!screen.queryByRole('button', { name: 'Retry synthesis' }), reserveStillClaimed: !!screen.queryByRole('region', { name: 'Retry reserve' }), paidCommands: vi.mocked(api.sendCommand).mock.calls.length }));
  expect(screen.queryByRole('button', { name: 'Retry synthesis' })).not.toBeInTheDocument();
  expect(screen.queryByRole('region', { name: 'Retry reserve' })).not.toBeInTheDocument();
});

test('deadline refresh closes Retry while preserving held money until confirmed cleanup, then stops polling', async () => {
  vi.clearAllMocks();
  vi.useFakeTimers();
  const expires = Date.parse('2026-12-06T20:30:00Z');
  vi.setSystemTime(expires - 1000);
  const model = structuredClone(fixture) as any;
  model.snapshot.run.status = 'completed_with_limitations';
  model.snapshot.run.execution_mode = 'live';
  model.snapshot.retry_eligible = true;
  model.snapshot.retryable_stages = ['synthesis'];
  model.snapshot.retry_reserve = { amount_usd: '0.38', expires_at: new Date(expires).toISOString(), release_available: true };
  const snapshotTimes: number[] = [];
  vi.mocked(api.refreshSession).mockResolvedValue({ owner_id: 'owner_test', profile: 'development', csrf_token: null });
  vi.mocked(api.pendingCommand).mockReturnValue(null);
  vi.mocked(api.onAccessChange).mockReturnValue(() => {});
  vi.mocked(api.readApi).mockImplementation(async path => {
    if (path === '/health') return { mode: 'simulated', paid_access_configured: false } as never;
    if (path === '/api/meetings') return { items: [structuredClone(model.meeting)], next_cursor: null } as never;
    if (path.endsWith('/snapshot')) {
      snapshotTimes.push(Date.now());
      const snapshot = structuredClone(model.snapshot);
      if (Date.now() >= expires) {
        snapshot.retry_eligible = false;
        snapshot.retryable_stages = [];
      }
      if (Date.now() >= expires + 60_000) snapshot.retry_reserve = null;
      return snapshot as never;
    }
    if (path.endsWith('/outcomes') || path.endsWith('/uploads')) return { items: [] } as never;
    return structuredClone(model.meeting) as never;
  });
  sessionStorage.setItem('round-robin:current-local-comparison:v1', JSON.stringify({ meetingId: model.meeting.id, runId: model.snapshot.run.id }));
  await act(async () => { render(<LiveWorkspace />); });
  expect(screen.getByRole('button', { name: 'Retry synthesis' })).toBeInTheDocument();
  await act(async () => { await vi.advanceTimersByTimeAsync(999); });
  expect(snapshotTimes).toEqual([expires - 1000]);
  await act(async () => { await vi.advanceTimersByTimeAsync(1); });
  expect(snapshotTimes).toEqual([expires - 1000, expires]);
  expect(screen.queryByRole('button', { name: 'Retry synthesis' })).not.toBeInTheDocument();
  expect(screen.getByRole('region', { name: 'Retry reserve' })).toHaveTextContent('$0.38 is held');
  expect(screen.getByRole('button', { name: 'Discard remaining retry' })).toBeInTheDocument();
  await act(async () => { await vi.advanceTimersByTimeAsync(30_000); });
  expect(snapshotTimes).toEqual([expires - 1000, expires, expires + 30_000]);
  expect(screen.getByRole('region', { name: 'Retry reserve' })).toHaveTextContent('$0.38 is held');
  await act(async () => { await vi.advanceTimersByTimeAsync(30_000); });
  expect(snapshotTimes).toEqual([expires - 1000, expires, expires + 30_000, expires + 60_000]);
  expect(screen.queryByRole('region', { name: 'Retry reserve' })).not.toBeInTheDocument();
  expect(screen.queryByRole('button', { name: 'Discard remaining retry' })).not.toBeInTheDocument();
  await act(async () => { await vi.advanceTimersByTimeAsync(120_000); });
  expect(snapshotTimes).toHaveLength(4);
  expect(api.sendCommand).not.toHaveBeenCalled();
});
