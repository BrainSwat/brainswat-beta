/** Calls `run` soon after it is asked for, however many ask meanwhile, one at a time and at most once in `gap` ms. A steady
 *  stream of requests (agents at work send events all the time) never puts it off. */
export function paced(run: () => Promise<unknown>, soon = 250, gap = 1000): { ask: () => void; stop: () => void } {
  let timer: ReturnType<typeof setTimeout> | undefined;
  let running = false;
  let again = false;
  let ended = -Infinity;
  let stopped = false;
  const go = () => {
    timer = undefined;
    running = true;
    void run().catch(() => undefined).finally(() => {
      running = false;
      ended = Date.now();
      if (again) { again = false; ask(); }
    });
  };
  const ask = () => {
    if (stopped || timer !== undefined) return;
    if (running) { again = true; return; }
    timer = setTimeout(go, Math.max(soon, ended + gap - Date.now()));
  };
  return { ask, stop: () => { stopped = true; clearTimeout(timer); timer = undefined; } };
}

/** Which reading may leave out what a step of an agent does not change. One that comes while everything is being read may not: it
 *  overtakes that reading, which may be the one an operator's click waits for, and has to bring what it would have brought. */
export function readings(): { begin: (step: boolean) => boolean; end: (all: boolean) => void; due: (now: boolean) => void } {
  let going = 0, due = true; // `due`: everything has yet to be read
  return {
    begin: (step) => { const all = !step || due || going > 0; if (all) going += 1; return all; },
    end: (all) => { if (all) going -= 1; },
    due: (now) => { due = now; },
  };
}
