// Run with: npm test (Node's built-in test runner; no browser needed)
//
// Batch 4 Group 2 (Tasks 7/9): the frontend environment contract.
//  * frontend/.env.example defines no duplicate keys and only VITE_* variables;
//  * no secret-shaped variable name (SECRET/PASSWORD/TOKEN/API_KEY) is ever a
//    frontend variable -- backend credentials must never be prefixed VITE_;
//  * the only env vars the source may read are DEV (Vite built-in) and the
//    documented VITE_* set, so no new env read can bypass this review.
import assert from "node:assert/strict";
import { readFileSync, readdirSync } from "node:fs";
import { test } from "node:test";

const ALLOWED_SRC_ENV = new Set([
  "DEV",
  "VITE_API_BASE_URL",
  "VITE_MAX_FILE_MB",
  "VITE_MAX_FILES",
]);
const SECRET_NAME = /(SECRET|PASSWORD|TOKEN|API_KEY)/;

function envExampleLines() {
  return readFileSync(new URL("../.env.example", import.meta.url), "utf8").split("\n");
}

test("frontend/.env.example has no duplicate active definitions", () => {
  const seen = new Map();
  for (const line of envExampleLines()) {
    const match = line.match(/^([A-Z_][A-Z0-9_]*)=/);
    if (match) seen.set(match[1], (seen.get(match[1]) ?? 0) + 1);
  }
  const duplicates = [...seen.entries()].filter(([, n]) => n > 1).map(([name]) => name);
  assert.deepEqual(duplicates, []);
});

test("frontend/.env.example active variables are the documented VITE_ set only", () => {
  const active = envExampleLines()
    .map((line) => line.match(/^([A-Z_][A-Z0-9_]*)=/)?.[1])
    .filter(Boolean);
  assert.ok(active.length >= 1);
  for (const name of active) {
    assert.ok(name.startsWith("VITE_"), name);
    assert.ok(ALLOWED_SRC_ENV.has(name), name);
    assert.doesNotMatch(name, SECRET_NAME);
  }
});

test("commented frontend variables are documented names only (plus the build-time backend URL)", () => {
  const allowed = new Set([...ALLOWED_SRC_ENV, "RENDER_BACKEND_URL"]);
  for (const line of envExampleLines()) {
    const match = line.match(/^#\s*([A-Z_][A-Z0-9_]*)=/);
    if (match) {
      assert.ok(allowed.has(match[1]), match[1]);
      assert.doesNotMatch(match[1], SECRET_NAME);
    }
  }
});

test("frontend source reads only the documented env variables", () => {
  const srcDir = new URL("../src/", import.meta.url);
  const files = readdirSync(srcDir, { recursive: true })
    .filter((name) => /\.(js|jsx)$/.test(name))
    .map((name) => readFileSync(new URL(name, srcDir), "utf8"));
  const referenced = new Set();
  for (const text of files) {
    for (const match of text.matchAll(/import\.meta\.env\??\.([A-Z_][A-Z0-9_]*)/g)) {
      referenced.add(match[1]);
    }
  }
  assert.ok(referenced.size >= 1, "expected at least the API base URL reference");
  for (const name of referenced) {
    assert.ok(ALLOWED_SRC_ENV.has(name), `unexpected env reference in frontend source: ${name}`);
    assert.doesNotMatch(name, SECRET_NAME);
  }
});
