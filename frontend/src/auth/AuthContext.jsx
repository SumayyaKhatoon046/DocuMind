import { createContext, useCallback, useContext, useEffect, useReducer } from "react";
import { useNavigate } from "react-router-dom";
import * as authApi from "../services/auth.js";
import { clearAccessToken, getAccessToken } from "../services/authToken.js";
import { setOnAuthFailure, setNavigateToLogin } from "../services/api.js";
import {
  clearSilentRefreshSuppression,
  isSilentRefreshSuppressed,
} from "../services/logoutState.js";
import { authReducer, initialAuthState } from "./authReducer.js";
import { logoutWithRetry } from "./logoutFlow.js";

const AuthContext = createContext(null);

export function AuthProvider({ children }) {
  const [state, dispatch] = useReducer(authReducer, initialAuthState);
  const navigate = useNavigate();

  const applySession = useCallback((data) => {
    const accessToken = data?.access_token ?? getAccessToken() ?? null;
    dispatch({ type: "SESSION", user: data?.user ?? null, accessToken });
  }, []);

  const clearAuth = useCallback((authNotice = null) => {
    clearAccessToken();
    dispatch({ type: "AUTH_FAILURE", authNotice });
  }, []);

  const clearAuthNotice = useCallback(() => {
    dispatch({ type: "CLEAR_AUTH_NOTICE" });
  }, []);

  // Silent refresh on app load: a page reload keeps the session via the HttpOnly cookie.
  // StrictMode-safe: per-instance `active` + refreshAccessToken single-flight guarantee
  // exactly one /auth/refresh and that `applySession`/`loading` resolution still runs.
  useEffect(() => {
    let active = true;
    if (isSilentRefreshSuppressed()) {
      // A previous logout could not be confirmed by the server. Do not let the still-valid
      // HttpOnly cookie silently sign the user back in; an explicit login clears this flag.
      dispatch({ type: "NOT_AUTHENTICATED" });
      return () => {
        active = false;
      };
    }
    authApi
      .refreshSession()
      .then((data) => {
        if (active) applySession(data);
      })
      .catch(() => {
        if (!active) return;
        clearAccessToken();
        dispatch({ type: "NOT_AUTHENTICATED" });
      });
    return () => {
      active = false;
    };
  }, [applySession]);

  // Let the API layer clear auth + redirect to /login when a session dies (refresh failed).
  useEffect(() => {
    setOnAuthFailure((notice) => clearAuth(notice));
    setNavigateToLogin((to, options) => navigate(to, { replace: true, ...options }));
    return () => {
      setOnAuthFailure(null);
      setNavigateToLogin(null);
    };
  }, [clearAuth, navigate]);

  const login = useCallback(
    async (email, password) => {
      const data = await authApi.login(email, password);
      // MFA accounts: the password alone must not mark the user authenticated.
      // The caller completes the second factor via completeMfaLogin.
      if (data?.mfa_required) return data;
      applySession(data);
      clearSilentRefreshSuppression();
      return data;
    },
    [applySession]
  );

  const completeMfaLogin = useCallback(
    async (mfaToken, code) => {
      const data = await authApi.verifyMfaLogin(mfaToken, code);
      if (data?.mfa_required) return data;
      applySession(data);
      clearSilentRefreshSuppression();
      return data;
    },
    [applySession]
  );

  const completeMfaRecoveryLogin = useCallback(
    async (mfaToken, recoveryCode) => {
      const data = await authApi.verifyMfaRecoveryLogin(mfaToken, recoveryCode);
      if (data?.mfa_required) return data;
      applySession(data);
      clearSilentRefreshSuppression();
      return data;
    },
    [applySession]
  );

  const signup = useCallback(async (email, password) => {
    // Backend returns a session, but email is NOT verified yet. We deliberately do NOT
    // mark authenticated; the caller routes to email verification, then login.
    return authApi.signup(email, password);
  }, []);

  const logout = useCallback(async () => {
    const result = await logoutWithRetry(() => authApi.logout());
    clearAuth();
    return result;
  }, [clearAuth]);

  const value = {
    user: state.user,
    accessToken: state.accessToken, // in memory only
    loading: state.loading,
    isAuthenticated: state.isAuthenticated,
    authNotice: state.authNotice,
    login,
    completeMfaLogin,
    completeMfaRecoveryLogin,
    signup,
    logout,
    clearAuth,
    clearAuthNotice,
  };

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth() {
  const ctx = useContext(AuthContext);
  if (!ctx) throw new Error("useAuth must be used within an <AuthProvider>.");
  return ctx;
}

export default AuthContext;
