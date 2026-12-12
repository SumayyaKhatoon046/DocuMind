// Session-scoped flag used when logout could not reach the server. It only suppresses
// the automatic silent refresh, so the login page is not immediately bypassed by the
// still-valid HttpOnly cookie. It is NOT a server-side logout.
const KEY = "documind_suppress_silent_refresh";

function defaultStorage() {
  try {
    return globalThis.sessionStorage;
  } catch {
    return null;
  }
}

export function suppressSilentRefresh(store = defaultStorage()) {
  try {
    store?.setItem(KEY, "1");
  } catch {
    /* storage blocked: the warning still shows, only the suppression is unavailable */
  }
}

export function clearSilentRefreshSuppression(store = defaultStorage()) {
  try {
    store?.removeItem(KEY);
  } catch {
    /* ignore */
  }
}

export function isSilentRefreshSuppressed(store = defaultStorage()) {
  try {
    return store?.getItem(KEY) === "1";
  } catch {
    return false;
  }
}
