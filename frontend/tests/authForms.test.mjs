import assert from "node:assert/strict";
import { test } from "node:test";
import {
  checkVerifyToken,
  submitForgotPassword,
  submitLogin,
  submitResetPassword,
  submitSignup,
} from "../src/auth/formFlows.js";
import {
  MAX_PASSWORD_LENGTH,
  MIN_PASSWORD_LENGTH,
  isValidEmail,
  validateForgotPassword,
  validateLogin,
  validateResetPassword,
  validateSignup,
  validateVerifyEmailToken,
} from "../src/auth/validation.js";

// ---------- validation ----------
test("isValidEmail", () => {
  assert.equal(isValidEmail("a@example.com"), true);
  assert.equal(isValidEmail("  a@example.com  "), true);
  assert.equal(isValidEmail("a@"), false);
  assert.equal(isValidEmail("@b.com"), false);
  assert.equal(isValidEmail("nope"), false);
  assert.equal(isValidEmail(""), false);
  assert.equal(isValidEmail(null), false);
});

test("password policy mirrors backend: 12..128, non-blank", () => {
  assert.equal(validateSignup({ email: "a@example.com", password: "a".repeat(MIN_PASSWORD_LENGTH - 1) }).valid, false);
  assert.equal(validateSignup({ email: "a@example.com", password: "a".repeat(MIN_PASSWORD_LENGTH) }).valid, true);
  assert.equal(validateSignup({ email: "a@example.com", password: "a".repeat(MAX_PASSWORD_LENGTH + 1) }).valid, false);
  assert.equal(validateSignup({ email: "a@example.com", password: "            " }).valid, false); // blank
  assert.equal(validateSignup({ email: "a@example.com", password: "" }).valid, false);
});

test("login validation does not re-apply password policy (backend decides)", () => {
  assert.equal(validateLogin({ email: "a@example.com", password: "short" }).valid, true);
  assert.equal(validateLogin({ email: "a@example.com", password: "" }).valid, false);
  assert.equal(validateLogin({ email: "bad", password: "x".repeat(50) }).valid, false);
});

test("signup + reset require matching confirmation", () => {
  assert.equal(validateSignup({ email: "a@example.com", password: "a".repeat(12), passwordConfirm: "different".repeat(2) }).errors.passwordConfirm, "Passwords do not match.");
  assert.equal(validateSignup({ email: "a@example.com", password: "a".repeat(12), passwordConfirm: "a".repeat(12) }).valid, true);
  assert.equal(validateResetPassword({ token: "t", password: "a".repeat(12), passwordConfirm: "b".repeat(12) }).errors.passwordConfirm, "Passwords do not match.");
});

test("forgot-password validates email only", () => {
  assert.equal(validateForgotPassword({ email: "a@example.com" }).valid, true);
  assert.equal(validateForgotPassword({ email: "" }).valid, false);
});

test("reset-password requires a token", () => {
  assert.equal(validateResetPassword({ token: "", password: "a".repeat(12) }).valid, false);
  assert.equal(validateResetPassword({ token: "abc", password: "a".repeat(12) }).valid, true);
});

test("verify-email token required", () => {
  assert.equal(validateVerifyEmailToken("").valid, false);
  assert.equal(validateVerifyEmailToken("  ").valid, false);
  assert.equal(validateVerifyEmailToken("abc").valid, true);
  assert.equal(checkVerifyToken(undefined).valid, false);
});

// ---------- submit flows (injected async) ----------
test("submitLogin: client errors short-circuit before calling API", async () => {
  let called = false;
  const res = await submitLogin({ values: { email: "bad", password: "" }, login: async () => { called = true; } });
  assert.equal(res.ok, false);
  assert.equal(called, false);
  assert.ok(res.errors.email && res.errors.password);
});

test("submitLogin: success returns redirect to intended destination", async () => {
  const res = await submitLogin({
    values: { email: "a@example.com", password: "pw" },
    login: async () => ({ ok: true }),
    from: { pathname: "/documents", search: "?x=1" },
  });
  assert.equal(res.ok, true);
  assert.equal(res.redirect, "/documents?x=1");
});

test("submitLogin: server error surfaces backend message, no user-enumeration added", async () => {
  const res = await submitLogin({
    values: { email: "a@example.com", password: "wrong-password" },
    login: async () => { const e = new Error("x"); e.response = { data: { error: { message: "Invalid email or password." } } }; throw e; },
  });
  assert.equal(res.ok, false);
  assert.equal(res.serverError, "Invalid email or password."); // exactly what backend returned
});

test("submitSignup: valid calls signup + returns email for verify step", async () => {
  let received;
  const res = await submitSignup({
    values: { email: "A@Example.com", password: "a".repeat(12), passwordConfirm: "a".repeat(12) },
    signup: async (email, password) => { received = { email, password }; return { ok: true }; },
  });
  assert.equal(res.ok, true);
  assert.equal(res.email, "A@Example.com");
  assert.deepEqual(received, { email: "A@Example.com", password: "a".repeat(12) });
});

test("submitSignup: EMAIL_ALREADY_REGISTERED surfaced, not invented", async () => {
  const res = await submitSignup({
    values: { email: "a@example.com", password: "a".repeat(12), passwordConfirm: "a".repeat(12) },
    signup: async () => { const e = new Error("x"); e.response = { data: { error: { message: "An account with that email already exists." } } }; throw e; },
  });
  assert.equal(res.ok, false);
  assert.equal(res.serverError, "An account with that email already exists.");
});

test("submitForgotPassword: non-committal message, no enumeration", async () => {
  const res = await submitForgotPassword({ values: { email: "a@example.com" }, requestPasswordReset: async () => {} });
  assert.equal(res.ok, true);
  assert.equal(res.message, "If that account exists, a reset link has been prepared.");
  // invalid email short-circuits
  assert.equal((await submitForgotPassword({ values: { email: "x" }, requestPasswordReset: async () => {} })).ok, false);
});

test("submitResetPassword: token + matching password -> ok", async () => {
  let got;
  const res = await submitResetPassword({
    values: { token: "tok", password: "a".repeat(12), passwordConfirm: "a".repeat(12) },
    resetPassword: async (token, password) => { got = { token, password }; },
  });
  assert.equal(res.ok, true);
  assert.deepEqual(got, { token: "tok", password: "a".repeat(12) });
  // server rejection surfaced
  const bad = await submitResetPassword({
    values: { token: "tok", password: "a".repeat(12), passwordConfirm: "a".repeat(12) },
    resetPassword: async () => { const e = new Error("x"); e.response = { data: { error: { message: "This password reset link is invalid or has expired." } } }; throw e; },
  });
  assert.equal(bad.ok, false);
  assert.equal(bad.serverError, "This password reset link is invalid or has expired.");
});
