import test from "node:test";
import assert from "node:assert/strict";

import {
  clearSilentRefreshSuppression,
  isSilentRefreshSuppressed,
  suppressSilentRefresh,
} from "../src/services/logoutState.js";

function fakeStorage() {
  const values = new Map();
  return {
    getItem: (key) => (values.has(key) ? values.get(key) : null),
    setItem: (key, value) => values.set(key, String(value)),
    removeItem: (key) => values.delete(key),
  };
}

test("suppression is opt-in, readable and clearable", () => {
  const storage = fakeStorage();
  assert.equal(isSilentRefreshSuppressed(storage), false);
  suppressSilentRefresh(storage);
  assert.equal(isSilentRefreshSuppressed(storage), true);
  clearSilentRefreshSuppression(storage);
  assert.equal(isSilentRefreshSuppressed(storage), false);
});

test("blocked storage never throws", () => {
  const blocked = {
    getItem() {
      throw new Error("blocked");
    },
    setItem() {
      throw new Error("blocked");
    },
    removeItem() {
      throw new Error("blocked");
    },
  };
  assert.doesNotThrow(() => suppressSilentRefresh(blocked));
  assert.equal(isSilentRefreshSuppressed(blocked), false);
  assert.doesNotThrow(() => clearSilentRefreshSuppression(blocked));
});
