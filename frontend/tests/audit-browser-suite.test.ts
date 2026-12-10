import { EventEmitter } from 'node:events';
import { readFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { PassThrough } from 'node:stream';
import { devices } from '@playwright/test';
import { runInNewContext } from 'node:vm';
import ts from 'typescript';
import { expect, test } from 'vitest';
import { recordAuditOutcome } from './audit-outcome';


type BrowserJourney = (fixtures: { page: object; request: object }) => Promise<void>;

function declaredBrowserJourneys(file = 'live', modules: Record<string, unknown> = {}, stopPoll?: Error) {
  const hooks: BrowserJourney[] = [];
  const beforeAlls: BrowserJourney[] = [];
  const journeys = new Map<string, BrowserJourney>();
  const register = Object.assign((title: string, body: BrowserJourney) => { journeys.set(title, body); }, {
    beforeEach: (body: BrowserJourney) => { hooks.push(body); },
    afterEach: () => {},
    beforeAll: (body: BrowserJourney) => { beforeAlls.push(body); },
    afterAll: () => {},
    setTimeout: () => {},
    describe: { configure: () => {} },
  });
  const assertion = (value: unknown, message?: string) => ({
    toBe: (expected: unknown) => expect(value, message).toBe(expected),
    toEqual: (expected: unknown) => expect(value, message).toEqual(expected),
    toMatch: (pattern: RegExp) => expect(value, message).toMatch(pattern),
    toHaveLength: (length: number) => expect(value, message).toHaveLength(length),
    toHaveValue: (text: string) => expect(value, message).toMatchObject({ value: text }),
    toContain: (item: unknown) => expect(value, message).toContain(item),
    toBeVisible: () => expect(value, message).toMatchObject({ visible: true }),
    toBeDisabled: () => expect(value, message).toMatchObject({ disabled: true }),
  });
  const check = Object.assign(assertion, { poll() { throw stopPoll ?? new Error('Unexpected polling in browser test replay'); } });
  const path = `tests/e2e/${file}.spec.ts`;
  const source = readFileSync(`../${path}`, 'utf8');
  const { outputText } = ts.transpileModule(source, {
    compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2022 },
  });
  // Run the test definitions with in-memory browser/request fixtures. No service is started.
  runInNewContext(outputText, {
    Buffer, URL, crypto, exports: {}, process: { env: {}, cwd: () => process.cwd() },
    require(module: string) {
      if (module === './fixtures') return { test: register, expect: check };
      if (module === '../../contracts/sample.json') return { default: JSON.parse(readFileSync('../contracts/sample.json', 'utf8')) };
      if (Object.hasOwn(modules, module)) return modules[module];
      throw new Error(`Unrecognized browser test dependency: ${module}`);
    },
  }, { filename: path });
  return { hooks, beforeAlls, journeys };
}

async function exerciseUploadJourney(acceptUnselected: boolean) {
  const title = 'actual CORS text upload freezes only selected ready bytes in preflight';
  const exercise = declaredBrowserJourneys().journeys.get(title);
  expect(exercise, title).toBeTypeOf('function');
  const meetingId = 'meeting_browser_probe';
  const uploads = new Map<string, { id: string; selected: boolean }>();
  const drafted = () => [...uploads.values()].filter(upload => upload.selected).map(upload => upload.id);
  const locator = (name?: string | RegExp) => {
    const changeSelection = (selected: boolean) => {
      if (name === undefined) throw new Error('Selection control lacks its upload name');
      const upload = [...uploads].find(([filename]) => typeof name === 'string' ? name.includes(filename) : name?.test(filename))?.[1];
      if (!upload) throw new Error(`No uploaded file matches ${String(name)}`);
      upload.selected = selected;
    };
    return {
      visible: true, disabled: name === 'Start simulated review',
      fill: async () => {}, click: async () => {},
      check: async () => { if (name !== undefined) changeSelection(true); },
      uncheck: async () => changeSelection(false),
      setInputFiles: async (file: { name: string } | { name: string }[]) => {
        for (const { name: filename } of Array.isArray(file) ? file : [file]) {
          uploads.set(filename, { id: `upload_${uploads.size}`, selected: true });
        }
      },
      getByLabel: () => locator(),
    };
  };
  let responses = 0;
  const page = {
    goto: async () => {}, getByText: () => locator(), getByLabel: () => locator(),
    getByRole: (role: string, options?: { name?: string | RegExp }) => locator(role === 'checkbox' && responses === 2 ? undefined : options?.name),
    waitForResponse: async (receives: (response: object) => boolean) => {
      const creation = responses++ === 0;
      const path = creation ? '/api/meetings' : `/api/meetings/${meetingId}/preflight`;
      const result = {
        request: () => ({ method: () => 'POST' }),
        url: () => `http://127.0.0.1:8000${path}`,
        json: async () => creation ? { id: meetingId } : {
          input_manifest: (acceptUnselected ? [...uploads.values()].map(upload => upload.id) : drafted()).map(id => ({
            id, sha256: 'a'.repeat(64), recipients: ['anthropic', 'google', 'openai'],
          })),
          approved_public_terms: [],
        },
      };
      expect(receives(result)).toBe(true);
      return result;
    },
  };
  const request = { get: async () => ({ json: async () => ({ draft: { selected_attachment_ids: drafted() } }) }) };
  try {
    await exercise!({ page, request });
  } catch (error) {
    if (acceptUnselected && (error as { name?: string }).name === 'AssertionError' && uploads.size > drafted().length) return true;
    throw error;
  }
  expect(uploads.size).toBeGreaterThan(0);
  expect(responses).toBe(2);
  return false;
}

test('e2e-tests-5 detects unselected uploads being attached in the actual browser journey', async context => {
  expect(await exerciseUploadJourney(false)).toBe(false);
  recordAuditOutcome(context, 'e2e-tests-5', await exerciseUploadJourney(true));
});

test('e2e-tests-6 connected browser setup rejects a healthy service without disposable identity', async context => {
  let setup: ReturnType<typeof declaredBrowserJourneys>;
  try { setup = declaredBrowserJourneys(); }
  catch (error) {
    if (!/disposable.*(?:target|api|server)/i.test(String(error))) throw error;
    recordAuditOutcome(context, 'e2e-tests-6', true);
    return;
  }
  expect(setup.hooks.length).toBeGreaterThan(0);
  const endpoints: string[] = [];
  const page = { route: async () => {} };
  const request = {
    get: async (url: string) => {
      endpoints.push(url);
      return { ok: () => true, json: async () => ({ status: 'ok', mode: 'simulated', paid_access_configured: false }) };
    },
  };
  let refused = false;
  try { for (const hook of setup.hooks) await hook({ request, page }); }
  catch (error) {
    if (!/disposable|isolated/i.test(String(error))) throw error;
    refused = true;
  }
  if (!refused) expect(endpoints).toContain('http://127.0.0.1:8000/health');
  recordAuditOutcome(context, 'e2e-tests-6', refused);
});

async function requirementBoundsJourney(deadlineAlreadySaved: boolean) {
  const exercise = declaredBrowserJourneys().journeys.get('requirement and preference limits preserve entered lines and reserve budget and deadline slots');
  expect(exercise).toBeTypeOf('function');
  const meetingId = 'meeting_bounds_probe';
  const fields = new Map<string, string>();
  const locator = (name: string | RegExp = '') => ({
    visible: true,
    get value() { return fields.get(String(name)); },
    fill: async (value: string) => { fields.set(String(name), value); },
    click: async () => {},
    getByLabel: locator,
    evaluate: async (operation: (field: { checkValidity: () => boolean }) => unknown) =>
      operation({ checkValidity: () => (fields.get(String(name)) ?? '').split('\n').length <= 18 }),
  });
  let responses = 0;
  let readDraft = false;
  const page = {
    goto: async () => {}, getByText: locator, getByLabel: locator,
    getByRole: (_role: string, values: { name?: string | RegExp }) => locator(values.name),
    waitForResponse: async (matches: (response: object) => boolean) => {
      const create = responses++ === 0;
      const url = `http://127.0.0.1:8000/api/meetings${create ? '' : `/${meetingId}/draft`}`;
      const response = {
        request: () => ({ method: () => create ? 'POST' : 'PATCH' }),
        url: () => url,
        json: async () => create ? { id: meetingId } : {
          brief: {
            hard_requirements: [{ description: 'Budget' }, { description: 'Deadline' }, ...fields.get('/^Hard requirements/')!.split('\n').map(description => ({ description }))],
            preferences: fields.get('/^Preferences/')!.split('\n').map(description => ({ description })),
          },
        },
      };
      expect(matches(response)).toBe(true);
      return response;
    },
  };
  const request = { get: async () => {
    expect(fields.get('Deadline')).toBe('2027-01-31');
    readDraft = true;
    const hard_requirements = deadlineAlreadySaved ? [{ description: 'Budget' }, { description: 'Deadline' }] : [{ description: 'Budget' }];
    return { json: async () => ({ draft: { hard_requirements, preferences: [] } }) };
  } };
  try { await exercise!({ page, request }); }
  catch (error) {
    if (deadlineAlreadySaved && readDraft && (error as { name?: string }).name === 'AssertionError' && /length of 1/.test(String(error))) return false;
    throw error;
  }
  expect(readDraft).toBe(true);
  expect(responses).toBe(2);
  return true;
}

test('e2e-tests-8 tolerates the deadline being autosaved between valid browser inputs', async context => {
  expect(await requirementBoundsJourney(false)).toBe(true);
  recordAuditOutcome(context, 'e2e-tests-8', await requirementBoundsJourney(true));
});

test('e2e-tests-9 drains the visual test service stdout and stderr while waiting for health', async context => {
  const stop = new Error('Observe the service before checking readiness');
  const child = Object.assign(new EventEmitter(), { stdout: new PassThrough(), stderr: new PassThrough() });
  let stdio: unknown;
  const probe = {
    listen(_port: number, _host: string, callback: () => void) { callback(); },
    address: () => ({ port: 52101 }), close(callback: () => void) { callback(); },
  };
  const { beforeAlls } = declaredBrowserJourneys('visual', {
    'node:child_process': { spawn(_command: string, _args: string[], options: { stdio: unknown }) { stdio = options.stdio; return child; } },
    'node:fs/promises': { mkdtemp: async () => '/synthetic/visual-test', rm: async () => {} },
    'node:os': { tmpdir }, 'node:path': { join }, 'node:net': { createServer: () => probe },
  }, stop);
  expect(beforeAlls).toHaveLength(1);
  await expect(beforeAlls[0]({ page: {}, request: {} })).rejects.toBe(stop);
  expect(stdio).toBeDefined();
  const outputs = [child.stdout, child.stderr];
  const blocked = outputs.some((output, index) => {
    const piped = stdio === 'pipe' || (Array.isArray(stdio) && stdio[index + 1] === 'pipe');
    if (!piped || output.readableFlowing || output.listenerCount('readable')) return false;
    expect(output.write(Buffer.alloc(128 * 1024))).toBe(false);
    return true;
  });
  for (const output of outputs) output.destroy();
  recordAuditOutcome(context, 'e2e-tests-9', !blocked);
});

type BrowserProject = { use?: { browserName?: string; defaultBrowserType?: string } };

function localBrowserConfiguration() {
  const config = readFileSync('../playwright.config.ts', 'utf8');
  const { outputText } = ts.transpileModule(config, { compilerOptions: { module: ts.ModuleKind.CommonJS } });
  type BrowserServer = { reuseExistingServer?: boolean };
  const exported: { default?: { projects?: BrowserProject[]; webServer?: BrowserServer | BrowserServer[] } } = {};
  runInNewContext(outputText, { exports: exported, process: { env: {} }, require(module: string) {
    if (module === '@playwright/test') return { defineConfig: (value: unknown) => value, devices };
    throw new Error(`Unrecognized Playwright configuration dependency: ${module}`);
  } });
  expect(exported.default).toBeDefined();
  return exported.default!;
}

test('e2e-tests-10 configures more than one browser engine for connected verification', context => {
  const projects = localBrowserConfiguration().projects ?? [];
  expect(projects.length).toBeGreaterThan(0);
  const engines = new Set(projects.map(project => project.use?.browserName ?? project.use?.defaultBrowserType ?? 'chromium'));
  expect(engines.has('chromium')).toBe(true);
  recordAuditOutcome(context, 'e2e-tests-10', engines.size > 1);
});


test('tooling-ci-contracts-9 local browser verification refuses reuse of an existing development server', context => {
  const { webServer } = localBrowserConfiguration();
  const servers = webServer ? (Array.isArray(webServer) ? webServer : [webServer]) : [];
  expect(servers.length).toBeGreaterThan(0);
  recordAuditOutcome(context, 'tooling-ci-contracts-9', servers.every(server => server.reuseExistingServer !== true));
});
