import test from "node:test";
import assert from "node:assert/strict";

import { logoutWithRetry } from "../src/auth/logoutFlow.js";
import { LOGOUT_FAILURE_NOTICE } from "../src/auth/authNotices.js";

test("a successful logout is not retried", async () => {
  let calls = 0;
  let suppressed = 0;
  const result = await logoutWithRetry(
    async () => {
      calls += 1;
    },
    { onSuppress: () => (suppressed += 1) }
  );

  assert.deepEqual(result, { ok: true });
  assert.equal(calls, 1);
  assert.equal(suppressed, 0);
});

test("a failed logout is retried exactly once and can succeed", async () => {
  let calls = 0;
  let suppressed = 0;
  const result = await logoutWithRetry(
    async () => {
      calls += 1;
      if (calls === 1) throw new Error("network down");
    },
    { onSuppress: () => (suppressed += 1) }
  );

  assert.equal(result.ok, true);
  assert.equal(calls, 2);
  assert.equal(suppressed, 0);
});

test("two failures suppress silent refresh and warn that the server was not confirmed", async () => {
  let calls = 0;
  let suppressed = 0;
  const result = await logoutWithRetry(
    async () => {
      calls += 1;
      throw new Error("network down");
    },
    { onSuppress: () => (suppressed += 1) }
  );

  assert.equal(result.ok, false);
  assert.equal(result.notice, LOGOUT_FAILURE_NOTICE);
  assert.match(result.notice, /server could not confirm/i);
  assert.equal(calls, 2);
  assert.equal(suppressed, 1);
});
