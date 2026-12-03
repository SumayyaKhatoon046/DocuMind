// Client-side validation for auth forms. Pure functions. Server remains source of truth.
// No user-enumeration hints are added here; we only validate shape + the backend's own policy.

export const MIN_PASSWORD_LENGTH = 12; // matches backend passwords.MIN_PASSWORD_LENGTH
export const MAX_PASSWORD_LENGTH = 128; // matches backend passwords.MAX_PASSWORD_LENGTH

// Deliberately simple, not a deliverability check (backend uses email-validator).
const EMAIL_RE = /^[^\s@]+@[^\s@]+\.[^\s@]+$/;

export function isValidEmail(value) {
  return typeof value === "string" && EMAIL_RE.test(value.trim());
}

export function validateEmail(value) {
  const errors = {};
  if (typeof value !== "string" || value.trim() === "") errors.email = "Enter your email address.";
  else if (!isValidEmail(value)) errors.email = "Enter a valid email address.";
  return { valid: Object.keys(errors).length === 0, errors };
}

export function validatePassword(value, { label = "Password" } = {}) {
  const errors = {};
  if (typeof value !== "string" || value === "") {
    errors.password = `${label} is required.`;
  } else if (value.length < MIN_PASSWORD_LENGTH) {
    errors.password = `${label} must be at least ${MIN_PASSWORD_LENGTH} characters long.`;
  } else if (value.length > MAX_PASSWORD_LENGTH) {
    errors.password = `${label} must be at most ${MAX_PASSWORD_LENGTH} characters long.`;
  } else if (value.trim() === "") {
    errors.password = `${label} cannot be blank.`;
  }
  return { valid: Object.keys(errors).length === 0, errors };
}

export function validateLogin(values) {
  const errors = { ...validateEmail(values.email).errors };
  // Login only requires a non-empty password (no policy re-check; backend decides).
  if (typeof values.password !== "string" || values.password === "") errors.password = "Enter your password.";
  return { valid: Object.keys(errors).length === 0, errors };
}

export function validateSignup(values) {
  const errors = { ...validateEmail(values.email).errors, ...validatePassword(values.password).errors };
  if (values.password !== undefined && values.passwordConfirm !== undefined && values.password !== values.passwordConfirm) {
    errors.passwordConfirm = "Passwords do not match.";
  }
  return { valid: Object.keys(errors).length === 0, errors };
}

export function validateForgotPassword(values) {
  return validateEmail(values.email);
}

export function validateResetPassword(values) {
  const errors = { ...validatePassword(values.password).errors };
  if (!values.token || typeof values.token !== "string" || values.token.trim() === "") {
    errors.token = "This password reset link is invalid.";
  }
  if (values.password !== undefined && values.passwordConfirm !== undefined && values.password !== values.passwordConfirm) {
    errors.passwordConfirm = "Passwords do not match.";
  }
  return { valid: Object.keys(errors).length === 0, errors };
}

export function validateVerifyEmailToken(token) {
  const errors = {};
  if (typeof token !== "string" || token.trim() === "") errors.token = "This verification link is invalid.";
  return { valid: Object.keys(errors).length === 0, errors };
}
