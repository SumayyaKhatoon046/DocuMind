import assert from "node:assert/strict";
import { test } from "node:test";
import { extractUrlToken, stripUrlToken } from "../src/auth/urlToken.js";

// ---- reading new fragment links
test("reads a token from the URL fragment", () => {
  const result = extractUrlToken("#token=frag-value", "");
  assert.equal(result.token, "frag-value");
  assert.equal(result.fromFragment, true);
  assert.equal(result.fromQuery, false);
});

// ---- legacy query compatibility
test("reads a legacy query-string token when no fragment token exists", () => {
  const result = extractUrlToken("", "?token=query-value");
  assert.equal(result.token, "query-value");
  assert.equal(result.fromFragment, false);
  assert.equal(result.fromQuery, true);
});

test("prefers the fragment token when both are present", () => {
  assert.equal(extractUrlToken("#token=new-value", "?token=old-value").token, "new-value");
});

test("falls back to the query token when the fragment token is empty", () => {
  assert.equal(extractUrlToken("#token=", "?token=legacy").token, "legacy");
  assert.equal(extractUrlToken("#token=%20%20", "?token=legacy").token, "legacy");
});

// ---- malformed / empty tokens are rejected safely
test("returns an empty token when neither location part carries one", () => {
  assert.equal(extractUrlToken("", "").token, "");
  assert.equal(extractUrlToken("#features", "?a=1").token, "");
});

test("rejects whitespace, control characters and malformed percent escapes", () => {
  assert.equal(extractUrlToken("#token=%20", "").token, "");
  assert.equal(extractUrlToken("#token=abc%00def", "").token, "");
  assert.equal(extractUrlToken("#token=%E0%A4%A", "").token, "");
  // A normal anchor is not treated as a token.
  assert.equal(extractUrlToken("#top", "").token, "");
});

test("does not throw on malformed input", () => {
  assert.doesNotThrow(() => extractUrlToken(undefined, undefined));
  assert.doesNotThrow(() => extractUrlToken("#%", "?%"));
});

// ---- cleaning the visible URL
test("strips the fragment token and keeps unrelated fragment parameters", () => {
  const { search, hash } = stripUrlToken("#token=secret&section=details", "");
  assert.equal(search, "");
  assert.equal(hash, "#section=details");
  assert.ok(!hash.includes("secret"));
});

test("strips both the fragment and query token values", () => {
  const { search, hash } = stripUrlToken("#token=new-value", "?token=old-value&lang=en");
  assert.equal(search, "?lang=en");
  assert.equal(hash, "");
});

test("removes a lone fragment token completely", () => {
  assert.deepEqual(stripUrlToken("#token=secret", ""), { search: "", hash: "" });
  assert.deepEqual(stripUrlToken("", "?token=secret"), { search: "", hash: "" });
});

test("leaves ordinary anchors and queries untouched", () => {
  const { search, hash } = stripUrlToken("#features", "?page=2");
  assert.equal(search, "?page=2");
  assert.equal(hash, "#features");
});

// ---- no token logging
test("extraction and cleaning never log the token", () => {
  const calls = [];
  const originals = {};
  for (const method of ["log", "info", "warn", "error", "debug"]) {
    originals[method] = console[method];
    console[method] = (...args) => calls.push(args);
  }
  try {
    const token = extractUrlToken("#token=super-secret-token", "?token=legacy-secret").token;
    stripUrlToken("#token=super-secret-token", "?token=legacy-secret");
    assert.equal(token, "super-secret-token");
  } finally {
    for (const method of Object.keys(originals)) console[method] = originals[method];
  }

  assert.deepEqual(calls, []);
});
