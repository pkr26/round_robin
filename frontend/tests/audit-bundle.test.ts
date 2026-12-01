import { expect, test, vi } from 'vitest';
import { recordAuditOutcome } from './audit-outcome';


test('sample-fixtures-ui-9 loads browser contracts when policy forbids compiling strings as code', async context => {
  const FunctionConstructor = globalThis.Function;
  let cspViolation: EvalError | undefined;
  const deny = () => {
    const error = new EvalError('String compilation is blocked by the test content security policy');
    if (!error.stack?.includes('/ajv/')) throw error;
    cspViolation = error;
    throw error;
  };
  const errorLog = vi.spyOn(console, 'error').mockImplementation(() => {});
  vi.stubGlobal('Function', new Proxy(FunctionConstructor, { apply: deny, construct: deny }));
  let loaded: typeof import('../app/contracts') | undefined;
  try {
    loaded = await import('../app/contracts');
  } catch (error) {
    if (error !== cspViolation) throw error;
  } finally {
    vi.stubGlobal('Function', FunctionConstructor);
    errorLog.mockRestore();
  }
  if (loaded) expect(loaded.sample.fictional).toBe(true);
  recordAuditOutcome(context, 'sample-fixtures-ui-9', loaded !== undefined);
});
