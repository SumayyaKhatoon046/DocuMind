import assert from "node:assert/strict";
import { test } from "node:test";
import { CSRF_COOKIE, HOST_CSRF_COOKIE, getCsrfToken } from "../src/services/csrf.js";

function withDocumentCookie(value, fn) {
  const hadDocument = Object.prototype.hasOwnProperty.call(globalThis, "document");
  const previous = globalThis.document;
  globalThis.document = { cookie: value };
  try {
    return fn();
  } finally {
    if (hadDocument) globalThis.document = previous;
    else delete globalThis.document;
  }
}

test("reads the legacy unprefixed CSRF cookie", () => {
  const value = withDocumentCookie(`${CSRF_COOKIE}=legacy-value`, getCsrfToken);
  assert.equal(value, "legacy-value");
});

test("reads the production __Host- CSRF cookie", () => {
  const value = withDocumentCookie(`${HOST_CSRF_COOKIE}=host-value`, getCsrfToken);
  assert.equal(value, "host-value");
});

test("prefers the __Host- cookie when both names exist", () => {
  const cookie = `${CSRF_COOKIE}=legacy-value; ${HOST_CSRF_COOKIE}=host-value`;
  assert.equal(withDocumentCookie(cookie, getCsrfToken), "host-value");
});

test("returns null when neither CSRF cookie is present", () => {
  assert.equal(withDocumentCookie("theme=dark; other=1", getCsrfToken), null);
  assert.equal(withDocumentCookie("", getCsrfToken), null);
});
