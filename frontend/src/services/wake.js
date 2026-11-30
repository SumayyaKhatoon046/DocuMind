// "Server waking up" logic (Phase 5).
//
// Why this exists: Render's FREE plan puts the backend to sleep after ~15 minutes without
// traffic. The first request afterwards can take about a minute, and while the server boots the
// browser often sees a plain "network error" (Render's temporary error page has no CORS
// headers). Without this file a visitor would just see "Not connected" and give up.
//
// What it does: before the first real request (and after a long quiet period) it "pings" the
// backend's /health until it answers, retrying every few seconds, and tells the page to show a
// friendly "waking up" banner while it waits. Only after that does the real request go out.
//
// Why ping first instead of retrying the real request: retrying an upload or a question could
// run it twice (double documents, double Gemini cost). /health is harmless to repeat.
//
// This file has NO imports on purpose (no Axios, no React): the ping function is passed in, so
// the logic can be tested with plain Node (frontend/tests/wake.test.mjs).

// Render sleeps after 15 minutes idle. We re-check a little earlier than that.
export const AWAKE_WINDOW_MS = 10 * 60 * 1000;

export const WAKE_FAILED_MESSAGE =
  "The server did not wake up in time. Wait a minute and press \"Check again\". " +
  "If this keeps happening, the site's VITE_API_BASE_URL or the server's ALLOWED_ORIGINS setting may be wrong.";

export function createWakeController({
  ping, // async () => health data; must throw if the server cannot be reached
  isWakingError = () => true, // true = "the server is probably still starting, try again"
  now = () => Date.now(),
  sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms)),
  maxWaitMs = 100_000, // Render needs about a minute; this leaves some slack
  retryDelayMs = 3_000,
  showBannerAfterMs = 4_000, // a slow first answer already counts as "waking up"
} = {}) {
  let lastAliveAt = null;
  let waking = false;
  let inFlight = null;
  const listeners = new Set();

  const setWaking = (value) => {
    if (waking === value) return;
    waking = value;
    listeners.forEach((fn) => fn());
  };

  async function run() {
    const startedAt = now();
    // If even the FIRST answer is slow, show the banner without waiting for a failure.
    const slowTimer = setTimeout(() => setWaking(true), showBannerAfterMs);
    try {
      for (;;) {
        try {
          const data = await ping();
          lastAliveAt = now();
          return data;
        } catch (err) {
          // A real answer from the server (for example a configuration error) is not a
          // "sleeping" problem: report it right away instead of waiting a minute.
          if (!isWakingError(err)) throw err;
          setWaking(true);
          if (now() - startedAt + retryDelayMs >= maxWaitMs) {
            throw new Error(WAKE_FAILED_MESSAGE);
          }
          await sleep(retryDelayMs);
        }
      }
    } finally {
      clearTimeout(slowTimer);
      setWaking(false);
      inFlight = null;
    }
  }

  return {
    // Resolves when the backend answers. Many callers at the same time share ONE waiting loop.
    // Returns the health data when it pinged, or undefined when the server was seen alive recently.
    ensureAwake({ force = false } = {}) {
      if (inFlight) return inFlight;
      const recentlyAlive = lastAliveAt !== null && now() - lastAliveAt < AWAKE_WINDOW_MS;
      if (recentlyAlive && !force) return Promise.resolve(undefined);
      inFlight = run();
      return inFlight;
    },
    // Call after any successful response: proof that the server is awake.
    markAlive() {
      lastAliveAt = now();
    },
    // Call when a real request got no answer: the server may have restarted or gone to sleep
    // since we last saw it, so the next request must check again instead of trusting the past.
    markStale() {
      lastAliveAt = null;
    },
    // For React's useSyncExternalStore.
    subscribe(listener) {
      listeners.add(listener);
      return () => listeners.delete(listener);
    },
    isWaking: () => waking,
  };
}
