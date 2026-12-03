// CSRF double-submit for /auth POSTs. The backend sets a READABLE `documind_csrf`
// cookie; JavaScript copies it into the X-CSRF-Token header. The `documind_refresh`
// cookie is HttpOnly and is NEVER read here. No token is stored by JS.

export const CSRF_COOKIE = "documind_csrf";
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
  return readCookie(CSRF_COOKIE);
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
