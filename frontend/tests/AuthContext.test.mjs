import assert from "node:assert/strict";
import { test } from "node:test";
import { authReducer, initialAuthState } from "../src/auth/authReducer.js";

const USER = { id: "u1", email: "a@example.com", email_verified: true };

test("initial state: loading, not authenticated, no token", () => {
  assert.deepEqual(initialAuthState, { user: null, accessToken: null, loading: true, isAuthenticated: false, authNotice: null });
});

test("LOADING toggles loading", () => {
  const s = authReducer({ ...initialAuthState, loading: false }, { type: "LOADING" });
  assert.equal(s.loading, true);
});

test("SESSION on login / silent-refresh success authenticates + stops loading", () => {
  const s = authReducer(initialAuthState, { type: "SESSION", user: USER, accessToken: "tok" });
  assert.equal(s.isAuthenticated, true);
  assert.equal(s.user, USER);
  assert.equal(s.accessToken, "tok"); // in-memory token mirrored
  assert.equal(s.loading, false);
});

test("SESSION with no user is not authenticated", () => {
  const s = authReducer(initialAuthState, { type: "SESSION", user: null, accessToken: null });
  assert.equal(s.isAuthenticated, false);
  assert.equal(s.loading, false);
});

test("NOT_AUTHENTICATED (initial check found no session) clears + stops loading", () => {
  const s = authReducer(initialAuthState, { type: "NOT_AUTHENTICATED" });
  assert.deepEqual(s, { user: null, accessToken: null, loading: false, isAuthenticated: false, authNotice: null });
});

test("LOGOUT clears user + token + authentication", () => {
  const authed = { user: USER, accessToken: "tok", loading: false, isAuthenticated: true };
  assert.deepEqual(authReducer(authed, { type: "LOGOUT" }), { user: null, accessToken: null, loading: false, isAuthenticated: false, authNotice: null });
});

test("AUTH_FAILURE (api refresh failed) clears everything", () => {
  const authed = { user: USER, accessToken: "tok", loading: false, isAuthenticated: true };
  assert.deepEqual(authReducer(authed, { type: "AUTH_FAILURE" }), { user: null, accessToken: null, loading: false, isAuthenticated: false, authNotice: null });
});

test("unknown action returns state unchanged", () => {
  assert.equal(authReducer(initialAuthState, { type: "???" }), initialAuthState);
});

test("AUTH_FAILURE with a notice stores it for the login page (zero-arg compatible)", () => {
  const authed = { user: USER, accessToken: "tok", loading: false, isAuthenticated: true };
  const notice = "Your session has expired. Please sign in again.";
  assert.deepEqual(authReducer(authed, { type: "AUTH_FAILURE", authNotice: notice }), {
    user: null,
    accessToken: null,
    loading: false,
    isAuthenticated: false,
    authNotice: notice,
  });
});

test("CLEAR_AUTH_NOTICE clears only the notice; no-op when already clear", () => {
  const withNotice = { user: USER, accessToken: "tok", loading: false, isAuthenticated: true, authNotice: "notice" };
  const cleared = authReducer(withNotice, { type: "CLEAR_AUTH_NOTICE" });
  assert.deepEqual(cleared, { ...withNotice, authNotice: null });
  assert.equal(authReducer(cleared, { type: "CLEAR_AUTH_NOTICE" }), cleared);
});

test("SESSION clears any stale notice", () => {
  const stale = { ...initialAuthState, authNotice: "notice" };
  const s = authReducer(stale, { type: "SESSION", user: USER, accessToken: "tok" });
  assert.equal(s.authNotice, null);
  assert.equal(s.isAuthenticated, true);
});
