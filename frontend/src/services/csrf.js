// CSRF double-submit for /auth POSTs. The backend sets a READABLE CSRF cookie;
// JavaScript copies it into the X-CSRF-Token header. The refresh cookie is HttpOnly and is
// NEVER read here. No token is stored by JS.
//
// Production uses the secure `__Host-documind_csrf` name; development and the legacy
// transition use `documind_csrf`. Prefer the prefixed cookie when both exist.

export const CSRF_COOKIE = "documind_csrf";
export const HOST_CSRF_COOKIE = "__Host-documind_csrf";
export const CSRF_COOKIE_NAMES = [HOST_CSRF_COOKIE, CSRF_COOKIE];
export const CSRF_HEADER = "X-CSRF-Token";

export function readCookie(name) {
  if (typeof document === "undefined" || !document.cookie) return null;
  const prefix = `${name}=`;
  const item = document.cookie
    .split(";")
    .map((part) => part.trim())
    .find((part) => part.startsWith(prefix));
  return item ? decodeURIComponent(item.slice(prefix.length)) : null;
}

export function getCsrfToken() {
  for (const name of CSRF_COOKIE_NAMES) {
    const value = readCookie(name);
    if (value) return value;
  }
  return null;
}

/**
 * Ensure a CSRF cookie exists, then return its value.
 * `api` is the axios instance; GET /auth/csrf sets the cookie (no CSRF needed to call it).
 */
export async function ensureCsrf(api, { csrfPath = "/auth/csrf" } = {}) {
  if (getCsrfToken()) return getCsrfToken();
  await api.get(csrfPath, { _skipAuthRetry: true });
  return getCsrfToken();
}
