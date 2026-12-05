import { expect } from 'vitest';

export type CoverageCaseFailure = { fullName: string; failureMessages: string[] };
export type CoverageReplayRunner = (label: string, injectFault: boolean, names?: string[]) => CoverageCaseFailure[];

function failureSignature(result: CoverageCaseFailure) {
  const errors = result.failureMessages.map(message => {
    const lines = message.split('\n');
    // Rendered DOM and elapsed time can differ between runs. The assertion site and message must agree.
    const site = lines.find(line => /\bat\b.*live-workspace\.test\.tsx:\d+/.test(line));
    return [lines[0], site ?? lines[1]];
  });
  return JSON.stringify([result.fullName, errors]);
}

export function detectsCoverageFault(run: CoverageReplayRunner) {
  const failed = run('Faulted suite', true);
  if (!failed.length) return false;
  const initialSignatures = new Set(failed.map(failureSignature));
  const repeated = run('Narrowed fault replay', true, failed.map(item => item.fullName))
    .filter(item => initialSignatures.has(failureSignature(item)));
  if (!repeated.length) return false;

  const names = repeated.map(item => item.fullName);
  const cleanBefore = run('Clean control before confirmation', false, names);
  const confirmed = run('Fault confirmation', true, names);
  const cleanAfter = run('Clean control after confirmation', false, names);
  expect([...cleanBefore, ...cleanAfter].map(item => item.fullName),
    'The selected cases also failed without the injected fault').toEqual([]);
  const repeatedSignatures = new Set(repeated.map(failureSignature));
  return confirmed.some(item => repeatedSignatures.has(failureSignature(item)));
}
