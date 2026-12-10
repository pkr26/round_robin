import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { runInNewContext } from 'node:vm';
import ts from 'typescript';
import { test, vi } from 'vitest';
import { ApiError, readApi } from '../app/api-client';
import { recordAuditOutcome } from './audit-outcome';


test('tooling-ci-contracts-2 loads the browser fixture through the production visual client', async context => {
  const { expect } = context;
  const spec = resolve('../tests/e2e/deep_visual.spec.ts');
  const content = readFileSync(spec, 'utf8');
  const source = ts.createSourceFile('deep_visual.spec.ts', content, ts.ScriptTarget.Latest, true);
  const meeting = source.statements.find(statement =>
    ts.isVariableStatement(statement) &&
    statement.declarationList.declarations.some(value => value.name.getText(source) === 'meeting'));
  const design = source.statements.find(statement => ts.isFunctionDeclaration(statement) && statement.name?.text === 'design');
  expect(meeting && design).toBeDefined();
  const fixtureCode = ts.transpileModule(
    [meeting!.getText(source), design!.getText(source), 'design("design_one")'].join('\n'),
    { compilerOptions: { target: ts.ScriptTarget.ES2022 } },
  ).outputText;
  type DesignFixture = { id: string; versions: Record<string, unknown>[] };
  const fixture = runInNewContext(fixtureCode, {}, { timeout: 250 }) as DesignFixture;
  expect(fixture.id).toBe('design_one');
  expect(fixture.versions).toHaveLength(1);
  const path = '/api/design-sessions/design_one';
  const response = (body: unknown) => new Response(JSON.stringify(body), { status: 200 });
  const control = {
    ...fixture,
    versions: fixture.versions.map(version => ({
      review_supplements: [],
      regression_review: { complete: true, pending_target_ids: [], unresolved_blockers: [], dispositions: [] },
      ...version,
    })),
  };
  const fetch = vi.fn().mockResolvedValueOnce(response(control)).mockResolvedValueOnce(response(fixture));
  vi.stubGlobal('fetch', fetch);
  try {
    expect(await readApi(path)).toEqual(control);
    try {
      expect(await readApi(path)).toEqual(fixture);
    } catch (error) {
      expect(error).toBeInstanceOf(ApiError);
      expect((error as ApiError).message).toContain('unsupported visual contract');
      const version = fixture.versions[0];
      expect('review_supplements' in version && 'regression_review' in version).toBe(false);
      recordAuditOutcome(context, 'tooling-ci-contracts-2', false);
      return;
    }
    recordAuditOutcome(context, 'tooling-ci-contracts-2', true);
  } finally {
    vi.unstubAllGlobals();
  }
});
