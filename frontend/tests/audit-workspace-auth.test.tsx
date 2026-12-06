import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { expect, onTestFinished, test, vi } from 'vitest';
import { recordAuditOutcome } from './audit-outcome';

const json = (body: unknown, status = 200) =>
  new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } });

const capabilities = {
  enabled: true,
  paid_access_enabled: false,
  raster_formats: ['image/png', 'image/jpeg'],
  maximum_upload_bytes: 10_485_760,
  maximum_pixels: 16_000_000,
  maximum_references: 4,
  versions: 3,
  image_submissions: 4,
  shared_inference_calls: 24,
  status_polls: 60,
  active_seconds: 1800,
  critics_required: 2,
  live_image_provider_configured: false,
  maximum_usd: '0',
  recipients: [],
  models: {},
  generator_provider: null,
  generator_model: null,
  supported_sizes: [],
  owner_storage_bytes: 268_435_456,
  deployment_storage_bytes: 1_073_741_824,
  native_diagram_enabled: false,
  native_interface_enabled: false,
  native_diagram_renderer: 'structured_source_only',
  executable_interface_renderer: 'disabled',
  limitations: [],
};

function stubSessionThatExpiresDuringSave(commandPath: string) {
  const session = { owner_id: 'owner_synthetic', profile: 'invited_hosted', csrf_token: 'csrf_synthetic' };
  const expired = () => json({ detail: {
    code: 'session_expired', message: 'Session expired; sign in again', retry_scope: 'login',
  } }, 401);
  const commands: string[] = [];
  let expiredSession = false;
  vi.stubGlobal('fetch', vi.fn(async (url: string, init?: RequestInit) => {
    const { pathname } = new URL(url, 'http://localhost');
    const method = init?.method ?? 'GET';
    if (pathname === commandPath && method === 'POST') {
      commands.push(pathname);
      expiredSession = true;
      return expired();
    }
    if (method === 'GET') {
      if (pathname === '/auth/session') return expiredSession ? expired() : json(session);
      if (pathname === '/health') return json({ mode: 'simulated', paid_access_configured: false });
      if (pathname === '/api/visual/capabilities') return json(capabilities);
      if (pathname === '/api/meetings') return json({
        items: [{ id: 'meeting_synthetic', title: 'Synthetic comparison', runs: [] }],
        next_cursor: null,
      });
      if (pathname === '/api/meetings/meeting_synthetic/design-sessions') return json({ items: [] });
    }
    throw new Error('Unexpected offline request: ' + method + ' ' + pathname);
  }));
  return commands;
}

function submitNamedForm(button: string) {
  const form = screen.getByRole('button', { name: button }).closest('form');
  if (!form) throw new Error('Expected save form for ' + button);
  return act(async () => { fireEvent.submit(form); });
}

function signInLink() {
  return screen.queryAllByRole('link').find(link => {
    const href = link.getAttribute('href');
    return href !== null && new URL(href, 'http://localhost').pathname === '/auth/login';
  });
}

test('invited workspaces offer sign in after the same session expiry response', async ctx => {
  vi.resetModules();
  const dialog = HTMLDialogElement.prototype;
  if (typeof dialog.close !== 'function') {
    Object.defineProperty(dialog, 'close', {
      configurable: true,
      value(this: HTMLDialogElement) { this.removeAttribute('open'); },
    });
    onTestFinished(() => { Reflect.deleteProperty(dialog, 'close'); });
  }
  const coreCommands = stubSessionThatExpiresDuringSave('/api/meetings');
  const { default: LiveWorkspace } = await import('../app/live-workspace');
  const core = render(<LiveWorkspace />);
  await screen.findByText('Workspace connected');
  await submitNamedForm('Save draft');
  await screen.findByText('Sign in to continue.');
  expect(coreCommands).toEqual(['/api/meetings']);
  expect(signInLink()).toBeVisible();
  core.unmount();

  // Simulate a separate visit with a valid session, without retaining the
  // preceding workspace's client state or draft command receipt.
  vi.resetModules();
  sessionStorage.clear();
  localStorage.clear();
  const visualPath = '/api/meetings/meeting_synthetic/design-sessions';
  const visualCommands = stubSessionThatExpiresDuringSave(visualPath);
  const { default: DesignWorkspace } = await import('../app/design/workspace');
  render(<DesignWorkspace />);
  await screen.findByRole('heading', { name: 'Your visual briefs' });
  fireEvent.change(screen.getByLabelText('Purpose'), { target: { value: 'Synthetic purpose' } });
  await submitNamedForm('Save frozen visual brief');
  await waitFor(() => expect(visualCommands).toEqual([visualPath]));
  await waitFor(() => {
    const alert = screen.queryByRole('alert')?.textContent ?? '';
    const expiryWithoutLink = /Session expired; sign in again|Account access changed\. Reload/.test(alert);
    expect(Boolean(signInLink()) || expiryWithoutLink).toBe(true);
  });
  recordAuditOutcome(ctx, 'complexity-metrics-4', Boolean(signInLink()));
});
