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

function install(expires: number, state: {status: string, fence: boolean, read: (n: number) => any}) {
  vi.clearAllMocks();
  const model = structuredClone(fixture) as any;
  model.snapshot.run.status = state.status;
  model.snapshot.run.execution_mode = 'live';
  model.snapshot.run.configuration = {...model.snapshot.run.configuration, saved_state_unavailable: state.fence};
  model.snapshot.retry_eligible = false;
  model.snapshot.retryable_stages = [];
  model.snapshot.retry_reserve = {amount_usd: '0.217', expires_at: new Date(expires).toISOString(), release_available: true};
  const times: number[] = [];
  vi.mocked(api.refreshSession).mockResolvedValue({owner_id:'owner_test',profile:'development',csrf_token:null});
  vi.mocked(api.pendingCommand).mockReturnValue(null);
  vi.mocked(api.onAccessChange).mockReturnValue(() => {});
  vi.mocked(api.readApi).mockImplementation(async path => {
    if (path === '/health') return {mode:'simulated',paid_access_configured:false} as never;
    if (path === '/api/meetings') return {items:[structuredClone(model.meeting)],next_cursor:null} as never;
    if (path.endsWith('/snapshot')) {
      times.push(Date.now());
      const outcome = state.read(times.length);
      if (outcome instanceof Error) throw outcome;
      if (outcome === null) return {...structuredClone(model.snapshot),retry_reserve:null} as never;
      return structuredClone(model.snapshot) as never;
    }
    if (path.endsWith('/outcomes') || path.endsWith('/uploads')) return {items:[]} as never;
    return structuredClone(model.meeting) as never;
  });
  sessionStorage.setItem('round-robin:current-local-comparison:v1', JSON.stringify({meetingId:model.meeting.id,runId:model.snapshot.run.id}));
  return times;
}

test('tester: a distant deadline uses slow reads and then the remaining 17ms, with unmount closure', async () => {
  vi.useFakeTimers();
  const start = Date.parse('2026-12-31T23:59:20Z');
  vi.setSystemTime(start);
  const times = install(start+60_017,{status:'completed',fence:false,read:()=>true});
  let view: ReturnType<typeof render>;
  await act(async () => {view=render(<LiveWorkspace />);});
  await act(async () => {await vi.advanceTimersByTimeAsync(60_016);});
  expect(times).toEqual([start,start+30_000,start+60_000]);
  await act(async () => {await vi.advanceTimersByTimeAsync(1);});
  expect(times).toEqual([start,start+30_000,start+60_000,start+60_017]);
  view!.unmount();
  await act(async () => {await vi.advanceTimersByTimeAsync(300_000);});
  expect(times).toHaveLength(4);
  expect(api.sendCommand).not.toHaveBeenCalled();
});
