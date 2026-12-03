import { api, refreshAccessToken } from "./api.js";
import { clearAccessToken, setAccessToken } from "./authToken.js";
import { setSessionId } from "../utils/session.js";
import { CSRF_HEADER, ensureCsrf, getCsrfToken } from "./csrf.js";

// Re-export CSRF helper (name preserved).
export { getCsrfToken };

async function authPost(path, body = {}, config = {}) {
  const csrf = await ensureCsrf(api);
  const { data } = await api.post(path, body, { ...config, headers: { [CSRF_HEADER]: csrf, ...(config.headers || {}) } });
  return data;
}

// Put a backend session response into MEMORY (access token) + session id. Nothing in localStorage.
function applySession(data) {
  if (data?.access_token) setAccessToken(data.access_token);
  if (data?.session_id) setSessionId(data.session_id);
  return data;
}

export async function signup(email, password) {
  // P3: signup does NOT authenticate. The backend returns a session, but email is NOT
  // verified; we must NOT store an in-memory access token / session id or imply
  // `isAuthenticated`. Just return the backend response; caller routes to verify-email.
  return authPost("/auth/signup", { email, password });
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

/** Single-flight refresh (shared with the API client's 401 handling). */
export async function refreshSession() {
  return refreshAccessToken();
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
