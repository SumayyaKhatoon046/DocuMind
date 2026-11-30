import assert from "node:assert/strict";
import { test } from "node:test";
import { recheck } from "../src/utils/recheck.js";

test("Check again also refreshes a stuck document list", async () => {
  const calls = [];
  await recheck({
    check: async () => { calls.push("check"); },
    refresh: async () => { calls.push("refresh"); },
    hasListError: () => true,
  });
  assert.deepEqual(calls, ["check", "refresh"]);
});

test("Check again does not make an extra request when the list is healthy", async () => {
  const calls = [];
  await recheck({
    check: async () => { calls.push("check"); },
    refresh: async () => { calls.push("refresh"); },
    hasListError: () => false,
  });
  assert.deepEqual(calls, ["check"]);
});

test("the health probe always runs first, even when the list is stuck", async () => {
  const calls = [];
  await recheck({
    check: async () => { calls.push("check"); },
    refresh: async () => { calls.push("refresh"); },
    hasListError: () => true,
  });
  assert.equal(calls[0], "check");
});
