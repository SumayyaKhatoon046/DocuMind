// Run with: npm test (Node's built-in test runner; no browser or network needed)
import assert from "node:assert/strict";
import { test } from "node:test";
import { clearAccessToken, getAccessToken, setAccessToken } from "../src/services/authToken.js";
import { getSessionId, setSessionId } from "../src/utils/session.js";

const UUID = "6f0f7a3a-7f3a-4f3a-8f3a-6f0f7a3a7f3a";

function mockStorage() {
  const values = new Map();
  globalThis.localStorage = {
    getItem: (key) => (values.has(key) ? values.get(key) : null),
    setItem: (key, value) => values.set(key, String(value)),
  };
  return values;
}

test("access token lives in memory only and can be cleared", () => {
  setAccessToken("access-1");
  assert.equal(getAccessToken(), "access-1");
  clearAccessToken();
  assert.equal(getAccessToken(), null);
});

test("a backend-issued session ID replaces the anonymous browser ID", () => {
  const values = mockStorage();
  assert.equal(setSessionId("not-a-uuid"), false);
  assert.equal(values.size, 0);

  assert.equal(setSessionId(UUID), true);
  assert.equal(getSessionId(), UUID);
});
