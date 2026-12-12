// User-facing text for authentication failures. The backend code keeps its security
// meaning; this only decides how to explain it. No tokens are handled here.

const MESSAGES = {
  EMAIL_NOT_VERIFIED: "Verify your email address before signing in.",
  SESSION_REUSE_DETECTED: "Your session was ended for security reasons. Sign in again.",
  REFRESH_TOKEN_EXPIRED: "Your session expired. Sign in again.",
  REFRESH_TOKEN_ALREADY_ROTATED: "This session was already refreshed elsewhere. Sign in again.",
  SERVER_SHUTTING_DOWN: "The server is restarting. Try again in a moment.",
  DATABASE_UNAVAILABLE: "The service is temporarily unavailable. Try again in a moment.",
};

export const DEFAULT_AUTH_NOTICE = "Your session ended. Sign in again.";

export function authNoticeFor(errorOrCode) {
  const code =
    typeof errorOrCode === "string"
      ? errorOrCode
      : errorOrCode?.response?.data?.error?.code;
  return MESSAGES[code] || DEFAULT_AUTH_NOTICE;
}

export const LOGOUT_FAILURE_NOTICE =
  "You were signed out on this device, but the server could not confirm it. " +
  "Sign in again to end the server session.";
