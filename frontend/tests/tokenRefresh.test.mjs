import assert from "node:assert/strict";
import { test } from "node:test";
import {
  NON_REFRESHABLE_AUTH_PATHS,
  isAuthEndpoint,
  isNonRefreshableAuthPath,
  isUnauthorizedError,
  normalizePath,
  shouldAttemptRefresh,
  shouldClearAuthOnUnauthorized,
} from "../src/services/refreshToken.js";
import { createSingleFlight } from "../src/services/singleFlight.js";

const unauthorized = (url, extra = {}) => ({
  response: { status: 401 },
  config: { url, ...extra },
});

test("normalizePath strips query + leading slashes", () => {
  assert.equal(normalizePath("/auth/login?x=1"), "auth/login");
  assert.equal(normalizePath("chat"), "chat");
  assert.equal(normalizePath(""), "");
});

test("isAuthEndpoint detects /auth/*", () => {
  assert.equal(isAuthEndpoint("/auth/login"), true);
  assert.equal(isAuthEndpoint("/auth/refresh"), true);
  assert.equal(isAuthEndpoint("auth/me"), true);
  assert.equal(isAuthEndpoint("/chat"), false);
  assert.equal(isAuthEndpoint("/documents"), false);
  assert.equal(isAuthEndpoint("/authentication"), false); // not /auth/
});

test("non-refreshable auth endpoints are recognized", () => {
  for (const p of NON_REFRESHABLE_AUTH_PATHS) assert.equal(isNonRefreshableAuthPath(p), true, p);
  assert.equal(isNonRefreshableAuthPath("/chat"), false);
});

test("shouldAttemptRefresh: only 401 on a protected, non-auth, unretried request", () => {
  assert.equal(shouldAttemptRefresh(unauthorized("/chat")), true);
  assert.equal(shouldAttemptRefresh(unauthorized("/documents")), true);
  assert.equal(shouldAttemptRefresh(unauthorized("/documents/x", { _skipAuthRetry: true })), false);
  assert.equal(shouldAttemptRefresh(unauthorized("/chat", { _retriedAfterRefresh: true })), false);
  assert.equal(shouldAttemptRefresh(unauthorized("/auth/login")), false);
  assert.equal(shouldAttemptRefresh(unauthorized("/auth/signup")), false);
  assert.equal(shouldAttemptRefresh(unauthorized("/auth/refresh")), false);
  assert.equal(shouldAttemptRefresh(unauthorized("/auth/csrf")), false);
  assert.equal(shouldAttemptRefresh(unauthorized("/auth/logout")), false);
  assert.equal(shouldAttemptRefresh(unauthorized("/auth/me")), false); // auth endpoints manage tokens
  assert.equal(shouldAttemptRefresh({ response: { status: 403 }, config: { url: "/chat" } }), false);
  assert.equal(shouldAttemptRefresh({ response: { status: 500 }, config: { url: "/chat" } }), false);
  assert.equal(shouldAttemptRefresh({ config: { url: "/chat" } }), false); // no response
  assert.equal(shouldAttemptRefresh({ response: { status: 401 } }), false); // no config
  assert.equal(shouldAttemptRefresh({}), false);
});

test("shouldClearAuthOnUnauthorized: clears only after one retry already failed", () => {
  assert.equal(shouldClearAuthOnUnauthorized(unauthorized("/chat", { _retriedAfterRefresh: true })), true);
  assert.equal(shouldClearAuthOnUnauthorized(unauthorized("/chat")), false);
  assert.equal(shouldClearAuthOnUnauthorized(unauthorized("/auth/refresh", { _retriedAfterRefresh: true })), false);
  assert.equal(shouldClearAuthOnUnauthorized({ response: { status: 401 }, config: { url: "/chat", _skipAuthRetry: true, _retriedAfterRefresh: true } }), false);
});

test("N concurrent 401s + single-flight => exactly one refresh; all retried once", async () => {
  const flight = createSingleFlight();
  let refreshCalls = 0;
  const requestRefresh = () =>
    new Promise((resolve) => {
      refreshCalls++;
      setTimeout(() => resolve({ access_token: "new" }), 5);
    });

  const concurrent401s = Array.from({ length: 5 }, (_, i) => unauthorized(`/chat?q=${i}`));
  // each concurrent request asks to refresh; single-flight collapses to one
  const refreshes = await Promise.all(
    concurrent401s.map((err) => (shouldAttemptRefresh(err) ? flight.run(requestRefresh) : Promise.resolve(null)))
  );

  assert.equal(refreshCalls, 1);
  assert.equal(refreshes.filter(Boolean).length, 5);
});

test("isUnauthorizedError: true only for HTTP 401 responses", () => {
  assert.equal(isUnauthorizedError({ response: { status: 401 } }), true);
  assert.equal(isUnauthorizedError(unauthorized("/auth/account/delete")), true);
});

test("isUnauthorizedError: false for other statuses and malformed/network errors", () => {
  for (const status of [400, 403, 429, 500]) {
    assert.equal(isUnauthorizedError({ response: { status } }), false, String(status));
  }
  assert.equal(isUnauthorizedError({ request: {} }), false); // network error, no response
  assert.equal(isUnauthorizedError({ code: "ERR_NETWORK" }), false);
  assert.equal(isUnauthorizedError({ code: "ECONNABORTED" }), false); // timeout-style
  assert.equal(isUnauthorizedError(null), false);
  assert.equal(isUnauthorizedError(undefined), false);
  assert.equal(isUnauthorizedError({}), false);
  assert.equal(isUnauthorizedError({ response: {} }), false);
});
