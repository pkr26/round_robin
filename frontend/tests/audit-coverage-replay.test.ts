import { expect, test, vi } from 'vitest';
import { detectsCoverageFault, type CoverageCaseFailure, type CoverageReplayRunner } from './audit-coverage-replay';

function failure(name: string, headline: string, line: number, detail = ''): CoverageCaseFailure {
  return {
    fullName: name,
    failureMessages: [`${headline}\n${detail}\n    at check (/example/live-workspace.test.tsx:${line}:5)`],
  };
}

function replay(responses: (CoverageCaseFailure[] | Error)[]) {
  const run = vi.fn<CoverageReplayRunner>(() => { throw new Error('Unexpected replay'); });
  for (const response of responses) {
    run.mockImplementationOnce(() => {
      if (response instanceof Error) throw response;
      return response;
    });
  }
  return run;
}

const shippingHeadline = 'AssertionError: shipping estimate disappeared';
const deliveryHeadline = 'AssertionError: expected the written price';
const shipping = failure('read the shipping estimate', shippingHeadline, 72);
const delivery = failure('open the delivery quote', deliveryHeadline, 186, 'initial markup');
const confirmation = [true, true, false, true, false];

test('returns false after a healthy faulted suite', () => {
  const run = replay([[]]);
  expect(detectsCoverageFault(run)).toBe(false);
  expect(run).toHaveBeenCalledTimes(1);
});

test.each([
  { label: 'one-off failure', repeated: [] },
  { label: 'changed case', repeated: [failure(delivery.fullName, shippingHeadline, 72)] },
  { label: 'changed headline', repeated: [failure(shipping.fullName, 'AssertionError: postal code was rejected', 72)] },
  { label: 'changed assertion site', repeated: [failure(shipping.fullName, shippingHeadline, 141)] },
])('does not attribute a $label to the injected fault', ({ repeated }) => {
  const run = replay([[shipping], repeated]);
  expect(detectsCoverageFault(run)).toBe(false);
  expect(run.mock.calls.map(([, injectFault, cases]) => [injectFault, cases])).toEqual([
    [true, undefined], [true, [shipping.fullName]],
  ]);
});

test.each([2, 4])('rejects a repeatable failure observed in clean phase %i', failingPhase => {
  const responses = confirmation.map((injected, index) => (injected || index === failingPhase) ? [delivery] : []);
  const run = replay(responses);
  expect(() => detectsCoverageFault(run)).toThrow('also failed without the injected fault');
  expect(run.mock.calls.map(([, injected]) => injected)).toEqual(confirmation);
});

test.each([
  { order: 'shipping first', initial: [shipping, delivery] },
  { order: 'delivery first', initial: [delivery, shipping] },
])('recognizes the same failure signature with clean controls and $order', ({ initial }) => {
  const narrowed = failure(delivery.fullName, deliveryHeadline, 186, 'narrowed markup');
  const confirmed = failure(delivery.fullName, deliveryHeadline, 186, 'confirmation markup');
  const run = replay([initial, [narrowed], [], [confirmed], []]);
  expect(detectsCoverageFault(run)).toBe(true);
  expect(run.mock.calls.map(([, injected, names]) => [injected, names])).toEqual([
    [true, undefined], [true, initial.map(item => item.fullName)],
    [false, [delivery.fullName]], [true, [delivery.fullName]], [false, [delivery.fullName]],
  ]);
});

test('returns false when the failure signature changes during confirmation', () => {
  const changed = failure(delivery.fullName, deliveryHeadline, 204);
  const run = replay([[delivery], [delivery], [], [changed], []]);
  expect(detectsCoverageFault(run)).toBe(false);
  expect(run.mock.calls.map(([, injected]) => injected)).toEqual(confirmation);
});

test.each([0, 1, 2, 3, 4])('propagates a setup error from phase %i without further replay', failingPhase => {
  const setupError = new Error('worker could not construct the test environment');
  const responses = confirmation.map((injected, index) => index === failingPhase ? setupError : (injected ? [delivery] : []));
  const run = replay(responses);
  expect.assertions(2);
  try {
    detectsCoverageFault(run);
  } catch (error) {
    expect(error).toBe(setupError);
  }
  expect(run).toHaveBeenCalledTimes(failingPhase + 1);
});
