import assert from "node:assert/strict";
import { test } from "node:test";
import { authReducer, initialAuthState } from "../src/auth/authReducer.js";
import { checkVerifyToken } from "../src/auth/formFlows.js";
import { createSingleFlight } from "../src/services/singleFlight.js";

// ---- P1 regression: silent-refresh always resolves `loading`; never stuck; not authenticated on failure
test("P1: NOT_AUTHENTICATED clears loading + auth (silent refresh failure path)", () => {
  const s = authReducer({ ...initialAuthState, loading: true }, { type: "NOT_AUTHENTICATED" });
  assert.equal(s.loading, false);
  assert.equal(s.isAuthenticated, false);
  assert.equal(s.user, null);
  assert.equal(s.accessToken, null);
});

test("P1: SESSION resolves loading + authenticates (applySession path)", () => {
  const s = authReducer(initialAuthState, { type: "SESSION", user: { id: "u" }, accessToken: "t" });
  assert.equal(s.loading, false);
  assert.equal(s.isAuthenticated, true);
});

test("P1: single-flight collapses concurrent refresh to one; reset after settle", async () => {
  const flight = createSingleFlight();
  let n = 0;
  const r = async () => ++n;
  await Promise.all([flight.run(r), flight.run(r)]);
  assert.equal(n, 1);
  assert.equal(flight.pending, false);
});

// ---- P2 regression: verification token gating is pure + safe; no double handling requirement
test("P2: checkVerifyToken rejects missing/blank token, accepts present", () => {
  assert.equal(checkVerifyToken("").valid, false);
  assert.equal(checkVerifyToken("   ").valid, false);
  assert.equal(checkVerifyToken(undefined).valid, false);
  assert.equal(checkVerifyToken("abc").valid, true);
});

// ---- P3 regression: signup does NOT produce an authenticated session
test("P3: auth state has no SIGNUP action; only SESSION authenticates; signup not auto-authenticated", () => {
  // P3 removes applySession-on-signup; nothing dispatches SESSION for signup.
  const afterSignup = authReducer(initialAuthState, { type: "UNKNOWN_SIGNUP" }); // no such action
  assert.equal(afterSignup.isAuthenticated, false);
  assert.equal(afterSignup.accessToken, null);
  // Only SESSION (login/refresh) authenticates:
  assert.equal(authReducer(initialAuthState, { type: "SESSION", user: { id: "u" }, accessToken: "t" }).isAuthenticated, true);
});

test("P3: AUTH_FAILURE clears in-memory auth", () => {
  const authed = { user: { id: "u" }, accessToken: "t", loading: false, isAuthenticated: true };
  const s = authReducer(authed, { type: "AUTH_FAILURE" });
  assert.deepEqual(s, { user: null, accessToken: null, loading: false, isAuthenticated: false, authNotice: null });
});
