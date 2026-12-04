// Run with: npm test (Node's built-in test runner; no browser needed)
import assert from "node:assert/strict";
import { test } from "node:test";
import { assertVercelApiBaseUrl, normalizeApiBaseUrl } from "../build-env.mjs";

test("a local build does not require VITE_API_BASE_URL", () => {
  assert.equal(assertVercelApiBaseUrl({}), "");
  assert.equal(assertVercelApiBaseUrl({ VITE_API_BASE_URL: "/api" }), "");
});

test("Vercel accepts the same-origin /api prefix (with or without a trailing slash)", () => {
  assert.equal(assertVercelApiBaseUrl({ VERCEL: "1", VITE_API_BASE_URL: "/api" }), "/api");
  assert.equal(assertVercelApiBaseUrl({ VERCEL: "1", VITE_API_BASE_URL: " /api/ " }), "/api");
});

test("a Vercel build without VITE_API_BASE_URL fails instead of shipping a broken app", () => {
  assert.throws(
    () => assertVercelApiBaseUrl({ VERCEL: "1" }),
    /VITE_API_BASE_URL is required on Vercel/
  );
});

test("a Vercel build rejects a non-/api value (including a full backend URL)", () => {
  for (const value of ["/", "/api/v1", "http://localhost:8000", "https://api.example.com"]) {
    assert.throws(
      () => assertVercelApiBaseUrl({ VERCEL: "1", VITE_API_BASE_URL: value }),
      /must be exactly \/api on Vercel/
    );
  }
});

test("local development URLs and same-origin paths are normalized", () => {
  assert.equal(normalizeApiBaseUrl("http://localhost:8000/"), "http://localhost:8000");
  assert.equal(normalizeApiBaseUrl("https://api.example.com/base/"), "https://api.example.com/base");
  assert.equal(normalizeApiBaseUrl("/api/"), "/api");
  assert.equal(normalizeApiBaseUrl("/"), "/");
  assert.equal(normalizeApiBaseUrl("   "), "");
});

test("malformed or unsafe values are rejected", () => {
  assert.throws(() => normalizeApiBaseUrl("not a url"), /valid URL/);
  assert.throws(() => normalizeApiBaseUrl("ftp://example.com"), /http:\/\/ or https:\/\//);
  assert.throws(() => normalizeApiBaseUrl("https://user:pass@example.com"), /credentials/);
  assert.throws(() => normalizeApiBaseUrl("https://example.com?x=1"), /query string or fragment/);
  assert.throws(() => normalizeApiBaseUrl("//evil.example/api"), /same-origin path/);
  assert.throws(() => normalizeApiBaseUrl("/api path"), /same-origin path/);
});
