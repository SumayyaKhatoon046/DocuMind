// Pure state machine for authentication. No React, no I/O -> easy to unit test.
// The access token itself lives in memory in services/authToken.js; `accessToken`
// here mirrors it for consumers. We NEVER persist it to localStorage/cookies.

export const initialAuthState = Object.freeze({
  user: null, // { id, email, email_verified } | null
  accessToken: null, // in-memory only
  loading: true, // true while the initial silent refresh runs
  isAuthenticated: false,
  authNotice: null, // one-shot notice for the login page (e.g. expired session)
});

export function authReducer(state = initialAuthState, action) {
  switch (action.type) {
    case "LOADING":
      return { ...state, loading: true };

    case "SESSION": // login / silent-refresh success
      return {
        user: action.user ?? null,
        accessToken: action.accessToken ?? null,
        loading: false,
        isAuthenticated: Boolean(action.user),
        authNotice: null,
      };

    case "NOT_AUTHENTICATED": // initial check finished, no session
    case "LOGOUT":
    case "AUTH_FAILURE":
      return {
        user: null,
        accessToken: null,
        loading: false,
        isAuthenticated: false,
        authNotice: action.authNotice ?? null,
      };

    case "CLEAR_AUTH_NOTICE": // consumed by the login page after display
      return state.authNotice == null ? state : { ...state, authNotice: null };

    default:
      return state;
  }
}
