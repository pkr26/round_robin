// The former unsandboxed native browser path is quarantined unconditionally.
// Synthetic unit tests inject their own inert runtime; production has no opt-in.
export class NativeRendererQuarantined extends Error {}
export const errors = Object.freeze({ TimeoutError: class TimeoutError extends Error {} });
export const chromium = Object.freeze({
  async launch() {
    throw new NativeRendererQuarantined("Native interface renderer is quarantined");
  },
});
