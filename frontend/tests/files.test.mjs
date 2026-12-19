// Run with: npm test (Node's built-in test runner; no browser needed)
import assert from "node:assert/strict";
import { test } from "node:test";
import {
  MAX_FILES,
  MAX_FILE_MB,
  checkFilesWithLimits,
  resolveLimits,
} from "../src/utils/files.js";

const MB = 1024 * 1024;

test("a production build defaults to 10 MB / 1 file", () => {
  assert.deepEqual(resolveLimits({ DEV: false }), { maxFileMb: 10, maxFiles: 1 });
});

test("a development build keeps 10 MB / 5 files", () => {
  assert.deepEqual(resolveLimits({ DEV: true }), { maxFileMb: 10, maxFiles: 5 });
});

test("explicit VITE_ values override the defaults", () => {
  assert.deepEqual(
    resolveLimits({ DEV: false, VITE_MAX_FILE_MB: "8", VITE_MAX_FILES: "3" }),
    { maxFileMb: 8, maxFiles: 3 }
  );
});

test("invalid or non-positive values fall back to the defaults", () => {
  assert.deepEqual(
    resolveLimits({ DEV: false, VITE_MAX_FILE_MB: "nope", VITE_MAX_FILES: "0" }),
    { maxFileMb: 10, maxFiles: 1 }
  );
  assert.deepEqual(
    resolveLimits({ DEV: true, VITE_MAX_FILE_MB: "-1", VITE_MAX_FILES: "0.5" }),
    { maxFileMb: 10, maxFiles: 5 }
  );
});

test("Node (no Vite env) sees the production defaults", () => {
  assert.equal(MAX_FILE_MB, 10);
  assert.equal(MAX_FILES, 1);
});

test("a file exactly at the limit is accepted and one byte over is rejected", () => {
  const limits = { maxFileMb: 10, maxFiles: 1 };
  assert.equal(checkFilesWithLimits([{ name: "a.pdf", size: 10 * MB }], limits), null);
  const message = checkFilesWithLimits([{ name: "a.pdf", size: 10 * MB + 1 }], limits);
  assert.match(message, /limit is 10 MB/);
});

test("a second file is rejected when the limit is one file", () => {
  const message = checkFilesWithLimits(
    [{ name: "a.pdf", size: 10 }, { name: "b.pdf", size: 10 }],
    { maxFileMb: 10, maxFiles: 1 }
  );
  assert.match(message, /at most 1 file/);
});

test("unsupported and empty files are still rejected", () => {
  const limits = { maxFileMb: 10, maxFiles: 1 };
  assert.match(checkFilesWithLimits([{ name: "a.txt", size: 10 }], limits), /not supported/);
  assert.match(checkFilesWithLimits([{ name: "a.pdf", size: 0 }], limits), /is empty/);
  assert.match(checkFilesWithLimits([], limits), /No file was selected/);
});
