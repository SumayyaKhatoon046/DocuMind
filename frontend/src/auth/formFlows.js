// Pure, injectable submit flows for the auth forms. Keeps React pages thin and testable.
import { postLoginRedirect } from "../protectedRoute.js";
import {
  validateForgotPassword,
  validateLogin,
  validateResetPassword,
  validateSignup,
  validateVerifyEmailToken,
} from "./validation.js";

export function serverErrorMessage(err, fallback) {
  return err?.response?.data?.error?.message || err?.message || fallback;
}

/** Login: validate -> call login -> compute redirect. Returns {ok,errors,serverError,redirect}. */
export async function submitLogin({ values, login, from, fallbackRedirect = "/chat" }) {
  const { valid, errors } = validateLogin(values);
  if (!valid) return { ok: false, errors };
  try {
    await login(values.email.trim(), values.password);
    // `from` is location.state.from (set by ProtectedRoute). Accept it bare or pre-wrapped.
    const locationState = from && typeof from === "object" && "from" in from ? from : { from };
    return { ok: true, redirect: postLoginRedirect(locationState, fallbackRedirect) };
  } catch (err) {
    return { ok: false, serverError: serverErrorMessage(err, "Could not sign in. Please try again.") };
  }
}

/** Signup: validate -> call signup -> signal verification step. */
export async function submitSignup({ values, signup }) {
  const { valid, errors } = validateSignup(values);
  if (!valid) return { ok: false, errors };
  try {
    const data = await signup(values.email.trim(), values.password);
    return { ok: true, email: values.email.trim(), data };
  } catch (err) {
    return { ok: false, serverError: serverErrorMessage(err, "Could not create your account. Please try again.") };
  }
}

/** Forgot password: validate -> request reset. Generic message (no user-enumeration). */
export async function submitForgotPassword({ values, requestPasswordReset }) {
  const { valid, errors } = validateForgotPassword(values);
  if (!valid) return { ok: false, errors };
  try {
    await requestPasswordReset(values.email.trim());
    // Non-committal: never reveal whether the account exists.
    return { ok: true, message: "If that account exists, a reset link has been prepared." };
  } catch (err) {
    return { ok: false, serverError: serverErrorMessage(err, "Could not request a reset. Please try again.") };
  }
}

/** Reset password: validate token+password -> reset. */
export async function submitResetPassword({ values, resetPassword }) {
  const { valid, errors } = validateResetPassword(values);
  if (!valid) return { ok: false, errors };
  try {
    await resetPassword(values.token, values.password);
    return { ok: true, message: "Password changed. Sign in again with your new password." };
  } catch (err) {
    return { ok: false, serverError: serverErrorMessage(err, "Could not reset your password. Please try again.") };
  }
}

/** Verify email: validate token present. */
export function checkVerifyToken(token) {
  return validateVerifyEmailToken(token);
}
