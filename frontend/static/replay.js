/* Replay a recorded run: the steps it went through, sped up.
 *
 * A run takes minutes; the demo has seconds. Each recorded step carries `t`,
 * its seconds since the run started (api/jobs.py records them). The gaps
 * between steps are scaled so the whole run plays in about `targetMs`, and no
 * step flashes by in less than `minStepMs`. Nothing here calls a model — it is
 * a recording, so it costs nothing and works with the demo budget at zero.
 *
 * replayRun(steps, render, { targetMs = 18000, minStepMs = 400, signal })
 *   render(step) is called once per step, in order. Aborting `signal` (the
 *   "Skip to result" button) stops at once; the promise still resolves.
 */
'use strict';

(function () {
  function pause(ms, signal) {
    return new Promise((resolve) => {
      if (signal && signal.aborted) return resolve();
      const timer = setTimeout(resolve, ms);
      if (signal) signal.addEventListener('abort', () => { clearTimeout(timer); resolve(); }, { once: true });
    });
  }

  async function replayRun(steps, render, opts = {}) {
    const targetMs = opts.targetMs ?? 18000;
    const minStepMs = opts.minStepMs ?? 400;
    const signal = opts.signal;
    if (!Array.isArray(steps) || !steps.length) return;

    const span = Math.max(Number(steps[steps.length - 1].t) || 0, 1e-6);
    const scale = targetMs / span;

    for (let i = 0; i < steps.length; i += 1) {
      if (signal && signal.aborted) return;
      render(steps[i]);
      if (i === steps.length - 1) break;
      const gap = (Number(steps[i + 1].t) - Number(steps[i].t)) * scale;
      await pause(Math.max(minStepMs, gap || 0), signal);
    }
  }

  globalThis.replayRun = replayRun;
})();
