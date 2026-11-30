import { api } from "./api.js";
import { clearAccessToken, setAccessToken } from "./authToken.js";
import { setSessionId } from "../utils/session.js";

const CSRF_COOKIE = "documind_csrf";
const CSRF_HEADER = "X-CSRF-Token";

// The refresh token is HttpOnly; JavaScript only sees the readable CSRF cookie.
function readCookie(name) {
  if (typeof document === "undefined" || !document.cookie) return null;
  const prefix = `${name}=`;
  const item = document.cookie.split(";").map((part) => part.trim()).find((part) => part.startsWith(prefix));
  return item ? decodeURIComponent(item.slice(prefix.length)) : null;
}

export function getCsrfToken() {
  return readCookie(CSRF_COOKIE);
}

async function ensureCsrf() {
  if (!getCsrfToken()) await api.get("/auth/csrf");
  return getCsrfToken();
}

async function authPost(path, body = {}) {
  const csrf = await ensureCsrf();
  const { data } = await api.post(path, body, { headers: { [CSRF_HEADER]: csrf } });
  return data;
}

function applySession(data) {
  if (data?.access_token) setAccessToken(data.access_token);
  if (data?.session_id) setSessionId(data.session_id);
  return data;
}

export async function signup(email, password) {
  return applySession(await authPost("/auth/signup", { email, password }));
}

export async function verifyEmail(token) {
  return authPost("/auth/verify-email", { token });
}

export async function resendVerification(email) {
  return authPost("/auth/resend-verification", { email });
}

export async function login(email, password) {
  return applySession(await authPost("/auth/login", { email, password }));
}

export async function requestPasswordReset(email) {
  return authPost("/auth/request-password-reset", { email });
}

export async function resetPassword(token, password) {
  return authPost("/auth/reset-password", { token, password });
}

export async function refreshSession() {
  return applySession(await authPost("/auth/refresh"));
}

export async function logout() {
  try {
    await authPost("/auth/logout");
  } finally {
    clearAccessToken();
  }
}

export async function getMe() {
  const { data } = await api.get("/auth/me");
  return data;
}
