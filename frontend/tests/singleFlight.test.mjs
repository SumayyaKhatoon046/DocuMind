import assert from "node:assert/strict";
import { test } from "node:test";
import { createSingleFlight } from "../src/services/singleFlight.js";

test("concurrent callers share ONE in-flight task (one refresh)", async () => {
  const flight = createSingleFlight();
  let calls = 0;
  const task = () =>
    new Promise((resolve) => {
      calls++;
      setTimeout(() => resolve(calls), 10);
    });

  const [a, b, c] = await Promise.all([flight.run(task), flight.run(task), flight.run(task)]);
  assert.equal(calls, 1, "underlying task ran exactly once");
  assert.equal(a, 1);
  assert.equal(b, 1);
  assert.equal(c, 1);
  assert.equal(flight.pending, false, "pending cleared after settle");
});

test("a call after settle starts a fresh task", async () => {
  const flight = createSingleFlight();
  let calls = 0;
  const task = async () => ++calls;
  assert.equal(await flight.run(task), 1);
  assert.equal(await flight.run(task), 2);
});

test("rejection clears pending and propagates; next caller retries fresh", async () => {
  const flight = createSingleFlight();
  let calls = 0;
  const failing = async () => {
    calls++;
    throw new Error("refresh failed");
  };
  await assert.rejects(() => flight.run(failing), /refresh failed/);
  assert.equal(flight.pending, false);
  // concurrent during failure share the same rejection
  calls = 0;
  await assert.rejects(() => Promise.all([flight.run(failing), flight.run(failing)]), /refresh failed/);
  assert.equal(calls, 1);
  // after rejection, a fresh attempt is allowed
  let ok = 0;
  assert.equal(await flight.run(async () => ++ok), 1);
});
