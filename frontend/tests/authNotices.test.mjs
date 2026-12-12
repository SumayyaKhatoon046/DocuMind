import test from "node:test";
import assert from "node:assert/strict";

import { DEFAULT_AUTH_NOTICE, authNoticeFor } from "../src/auth/authNotices.js";

test("known auth error codes keep their security meaning", () => {
  const expected = {
    EMAIL_NOT_VERIFIED: /verify your email/i,
    SESSION_REUSE_DETECTED: /security/i,
    REFRESH_TOKEN_EXPIRED: /expired/i,
    REFRESH_TOKEN_ALREADY_ROTATED: /already refreshed/i,
    SERVER_SHUTTING_DOWN: /restarting/i,
    DATABASE_UNAVAILABLE: /temporarily unavailable/i,
  };
  for (const [code, pattern] of Object.entries(expected)) {
    assert.match(authNoticeFor(code), pattern);
    assert.match(authNoticeFor({ response: { data: { error: { code } } } }), pattern);
  }
});

test("unknown or malformed errors fall back to the generic notice", () => {
  assert.equal(authNoticeFor("SOMETHING_ELSE"), DEFAULT_AUTH_NOTICE);
  assert.equal(authNoticeFor(undefined), DEFAULT_AUTH_NOTICE);
  assert.equal(authNoticeFor({ code: "ECONNABORTED" }), DEFAULT_AUTH_NOTICE);
});
