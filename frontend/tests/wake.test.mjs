// Run with:  npm test   (uses Node's built-in test runner; no extra packages needed)
import assert from "node:assert/strict";
import { test } from "node:test";
import { AWAKE_WINDOW_MS, createWakeController, WAKE_FAILED_MESSAGE } from "../src/services/wake.js";

// A fake clock so the tests are instant and never really wait.
function fakeClock() {
  let t = 1_000_000;
  return { now: () => t, sleep: async (ms) => { t += ms; }, advance: (ms) => { t += ms; } };
}

test("retries until the server answers, shows the banner, then hides it", async () => {
  const clock = fakeClock();
  let calls = 0;
  const seen = [];
  const wake = createWakeController({
    ping: async () => { calls += 1; if (calls < 4) throw new Error("network"); return { status: "ok" }; },
    now: clock.now, sleep: clock.sleep, showBannerAfterMs: 60_000,
  });
  wake.subscribe(() => seen.push(wake.isWaking()));
  const data = await wake.ensureAwake();
  assert.deepEqual(data, { status: "ok" });
  assert.equal(calls, 4);
  assert.deepEqual(seen, [true, false]); // banner on once, off once
  assert.equal(wake.isWaking(), false);
});

test("gives a friendly error after the maximum wait", async () => {
  const clock = fakeClock();
  const wake = createWakeController({
    ping: async () => { throw new Error("network"); },
    now: clock.now, sleep: clock.sleep, maxWaitMs: 10_000, retryDelayMs: 3_000, showBannerAfterMs: 60_000,
  });
  await assert.rejects(wake.ensureAwake(), { message: WAKE_FAILED_MESSAGE });
  assert.equal(wake.isWaking(), false);
});

test("a real error answer is reported immediately (no waiting)", async () => {
  const clock = fakeClock();
  let calls = 0;
  const wake = createWakeController({
    ping: async () => { calls += 1; throw Object.assign(new Error("bad config"), { response: { status: 500 } }); },
    isWakingError: (err) => !err.response,
    now: clock.now, sleep: clock.sleep, showBannerAfterMs: 60_000,
  });
  await assert.rejects(wake.ensureAwake(), { message: "bad config" });
  assert.equal(calls, 1);
});

test("skips the ping when the server was seen recently, unless forced", async () => {
  const clock = fakeClock();
  let calls = 0;
  const wake = createWakeController({
    ping: async () => { calls += 1; return { status: "ok" }; },
    now: clock.now, sleep: clock.sleep, showBannerAfterMs: 60_000,
  });
  await wake.ensureAwake();
  assert.equal(calls, 1);
  assert.equal(await wake.ensureAwake(), undefined); // recently alive: no ping
  assert.equal(calls, 1);
  await wake.ensureAwake({ force: true });
  assert.equal(calls, 2);
  clock.advance(AWAKE_WINDOW_MS + 1); // long quiet period: ping again
  await wake.ensureAwake();
  assert.equal(calls, 3);
});

test("markAlive (any successful response) counts as awake", async () => {
  const clock = fakeClock();
  let calls = 0;
  const wake = createWakeController({
    ping: async () => { calls += 1; return {}; },
    now: clock.now, sleep: clock.sleep, showBannerAfterMs: 60_000,
  });
  wake.markAlive();
  await wake.ensureAwake();
  assert.equal(calls, 0);
});

test("concurrent callers share one waiting loop", async () => {
  const clock = fakeClock();
  let calls = 0;
  const wake = createWakeController({
    ping: async () => { calls += 1; if (calls < 3) throw new Error("network"); return { status: "ok" }; },
    now: clock.now, sleep: clock.sleep, showBannerAfterMs: 60_000,
  });
  const results = await Promise.all([wake.ensureAwake(), wake.ensureAwake({ force: true }), wake.ensureAwake()]);
  assert.equal(calls, 3); // not 9
  assert.deepEqual(results, [{ status: "ok" }, { status: "ok" }, { status: "ok" }]);
});

test("a slow first answer shows the banner even without a failure", async () => {
  const seen = [];
  const wake = createWakeController({
    ping: () => new Promise((resolve) => setTimeout(() => resolve({ status: "ok" }), 60)),
    showBannerAfterMs: 10,
  });
  wake.subscribe(() => seen.push(wake.isWaking()));
  await wake.ensureAwake();
  assert.deepEqual(seen, [true, false]);
});

test("markStale forces a new check on the next request", async () => {
  const clock = fakeClock();
  let calls = 0;
  const wake = createWakeController({
    ping: async () => { calls += 1; return {}; },
    now: clock.now, sleep: clock.sleep, showBannerAfterMs: 60_000,
  });
  wake.markAlive();
  wake.markStale();
  await wake.ensureAwake();
  assert.equal(calls, 1);
});
