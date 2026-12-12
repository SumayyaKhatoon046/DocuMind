// Pure decision helpers for the 401 -> refresh -> retry-once flow. No I/O here.

// Auth endpoints manage tokens themselves; never auto-refresh-and-retry them.
// (In particular /auth/refresh must never trigger itself: no infinite retry loops.)
export const NON_REFRESHABLE_AUTH_PATHS = [
  "/auth/refresh",
  "/auth/login",
  "/auth/signup",
  "/auth/csrf",
  "/auth/logout",
];

export function normalizePath(url) {
  if (!url) return "";
  // Strip query string and any leading slashes; baseURL lives separately in axios.
  return String(url).split("?")[0].replace(/^\/+/, "");
}

export function isAuthEndpoint(url) {
  const path = normalizePath(url);
  return path === "auth" || path.startsWith("auth/");
}

export function isNonRefreshableAuthPath(url) {
  const path = normalizePath(url);
  return NON_REFRESHABLE_AUTH_PATHS.some((p) => normalizePath(p) === path);
}

/**
 * Should this failed request trigger ONE single-flight refresh + retry?
 *  - only on HTTP 401
 *  - never on auth-token endpoints (login/signup/refresh/csrf/logout)
 *  - never twice for the same request (_retriedAfterRefresh) -> no infinite loop
 *  - never when explicitly skipped (_skipAuthRetry)
 */
export function shouldAttemptRefresh(error) {
  const config = error?.config;
  if (!config) return false;
  if (error?.response?.status !== 401) return false;
  if (config._skipAuthRetry) return false;
  if (config._retriedAfterRefresh) return false;
  if (isNonRefreshableAuthPath(config.url)) return false;
  if (isAuthEndpoint(config.url)) return false;
  return true;
}

/** True only for an HTTP 401 response error. Pure: no side effects, safe on any value. */
export function isUnauthorizedError(error) {
  return error?.response?.status === 401;
}

/** A retried request that still 401s means auth is dead: clear + send to login. */
export function shouldClearAuthOnUnauthorized(error) {
  const config = error?.config;
  if (!config) return false;
  if (error?.response?.status !== 401) return false;
  if (config._skipAuthRetry) return false;
  if (isAuthEndpoint(config.url)) return false;
  return Boolean(config._retriedAfterRefresh);
}
