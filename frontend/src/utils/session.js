// The session ID is a random UUID kept in localStorage. It is NOT a password:
// it only tells the backend which private folder belongs to this browser.
const KEY = "documind_session_id";

// The backend only accepts UUID v4. If the stored value was edited by hand, replace it.
const UUID_V4 = /^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i;

// Used only when localStorage is blocked. Kept in memory so the SAME id is reused for every
// request of this tab (Phase 1 created a new one on every call, which would have split an
// upload and the following "list documents" call into two different sessions).
let fallbackId = null;

export function getSessionId() {
  try {
    let id = localStorage.getItem(KEY);
    if (!id || !UUID_V4.test(id)) {
      id = crypto.randomUUID();
      localStorage.setItem(KEY, id);
    }
    return id;
  } catch {
    // localStorage blocked (private mode): fall back to a per-tab ID
    if (!fallbackId) fallbackId = crypto.randomUUID();
    return fallbackId;
  }
}

// After signup/login/refresh the backend returns the session ID that belongs to the user.
// Replacing the anonymous browser ID is what makes X-Session-ID a protected value in prod.
export function setSessionId(value) {
  if (!UUID_V4.test(value || "")) return false;
  try {
    localStorage.setItem(KEY, value);
  } catch {
    fallbackId = value;
  }
  return true;
}
