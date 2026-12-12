import assert from "node:assert/strict";
import test from "node:test";

import { submitLogin, submitMfaLogin, submitMfaRecoveryLogin } from "../src/auth/formFlows.js";

const goodLogin = { email: "a@example.com", password: "pw" };

test("submitLogin: MFA-required response is not treated as a completed login", async () => {
  const res = await submitLogin({
    values: goodLogin,
    login: async () => ({ mfa_required: true, mfa_token: "challenge-123" }),
  });
  assert.equal(res.ok, false);
  assert.equal(res.mfaRequired, true);
  assert.equal(res.mfaToken, "challenge-123");
  assert.equal(res.redirect, undefined);
});

test("submitLogin: ordinary session still redirects", async () => {
  const res = await submitLogin({
    values: goodLogin,
    login: async () => ({ user: { id: "u1" }, access_token: "tok" }),
  });
  assert.equal(res.ok, true);
  assert.equal(res.redirect, "/chat");
});

test("submitMfaLogin: malformed codes short-circuit before calling the API", async () => {
  let called = false;
  for (const code of ["", "12345", "1234567", "abcdef", "12 34"]) {
    const res = await submitMfaLogin({
      values: { code },
      completeMfaLogin: async () => {
        called = true;
      },
      mfaToken: "challenge-123",
    });
    assert.equal(res.ok, false, code);
    assert.ok(res.errors.code, code);
  }
  assert.equal(called, false);
});

test("submitMfaLogin: valid code completes login and redirects (spaces/hyphens stripped)", async () => {
  let seen = null;
  const res = await submitMfaLogin({
    values: { code: "123 456" },
    completeMfaLogin: async (token, code) => {
      seen = { token, code };
      return { user: { id: "u1" }, access_token: "tok" };
    },
    mfaToken: "challenge-123",
    from: { pathname: "/documents" },
  });
  assert.deepEqual(seen, { token: "challenge-123", code: "123456" });
  assert.equal(res.ok, true);
  assert.equal(res.redirect, "/documents");
});

test("submitMfaRecoveryLogin: valid code is normalized and flags re-enrolment", async () => {
  let seen = null;
  const res = await submitMfaRecoveryLogin({
    values: { recoveryCode: "abcd-efgh-jklm-nopq" },
    completeMfaRecoveryLogin: async (token, code) => {
      seen = { token, code };
      return { user: { id: "u1" }, access_token: "tok", mfa_reenrollment_required: true };
    },
    mfaToken: "challenge-123",
    from: { pathname: "/documents" },
  });
  assert.deepEqual(seen, { token: "challenge-123", code: "ABCDEFGHJKLM" + "NOPQ" });
  assert.equal(res.ok, true);
  assert.equal(res.mfaReenrollmentRequired, true);
  assert.equal(res.redirect, "/documents");
});

test("submitMfaRecoveryLogin: malformed codes short-circuit before calling the API", async () => {
  let called = false;
  for (const recoveryCode of ["", "ABCD-EFGH", "123456", "ABCD-EFGH-JKLM-NOP!", "ABCD-EFGH-JKLM-NOPQ1"]) {
    const res = await submitMfaRecoveryLogin({
      values: { recoveryCode },
      completeMfaRecoveryLogin: async () => {
        called = true;
      },
      mfaToken: "challenge-123",
    });
    assert.equal(res.ok, false, recoveryCode);
    assert.ok(res.errors.recoveryCode, recoveryCode);
  }
  assert.equal(called, false);
});

test("submitMfaRecoveryLogin: server rejection surfaces the backend message", async () => {
  const res = await submitMfaRecoveryLogin({
    values: { recoveryCode: "ABCD-EFGH-JKLM-NOPQ" },
    completeMfaRecoveryLogin: async () => {
      throw { response: { data: { error: { message: "That two-factor code is invalid or has expired." } } } };
    },
    mfaToken: "challenge-123",
  });
  assert.equal(res.ok, false);
  assert.match(res.serverError, /invalid or has expired/);
});

test("submitMfaLogin: server rejection surfaces the backend message", async () => {
  const res = await submitMfaLogin({
    values: { code: "123456" },
    completeMfaLogin: async () => {
      throw { response: { data: { error: { message: "That two-factor code is invalid or has expired." } } } };
    },
    mfaToken: "challenge-123",
  });
  assert.equal(res.ok, false);
  assert.match(res.serverError, /invalid or has expired/);
});
