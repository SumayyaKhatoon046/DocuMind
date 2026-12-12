// Retry a failed logout exactly once. If both attempts fail, suppress the automatic
// silent refresh (UX only; the server session may still be active) and report it.
import { LOGOUT_FAILURE_NOTICE } from "../auth/authNotices.js";
import { suppressSilentRefresh } from "../services/logoutState.js";

export async function logoutWithRetry(requestLogout, { onSuppress = suppressSilentRefresh } = {}) {
  let lastError = null;
  for (let attempt = 0; attempt < 2; attempt += 1) {
    try {
      await requestLogout();
      return { ok: true };
    } catch (error) {
      lastError = error;
    }
  }
  onSuppress();
  return { ok: false, error: lastError, notice: LOGOUT_FAILURE_NOTICE };
}
