import { createContext, useCallback, useContext, useEffect, useReducer } from "react";
import { useNavigate } from "react-router-dom";
import * as authApi from "../services/auth.js";
import { clearAccessToken, getAccessToken } from "../services/authToken.js";
import { setOnAuthFailure, setNavigateToLogin } from "../services/api.js";
import { authReducer, initialAuthState } from "./authReducer.js";

const AuthContext = createContext(null);

export function AuthProvider({ children }) {
  const [state, dispatch] = useReducer(authReducer, initialAuthState);
  const navigate = useNavigate();

  const applySession = useCallback((data) => {
    const accessToken = data?.access_token ?? getAccessToken() ?? null;
    dispatch({ type: "SESSION", user: data?.user ?? null, accessToken });
  }, []);

  const clearAuth = useCallback(() => {
    clearAccessToken();
    dispatch({ type: "AUTH_FAILURE" });
  }, []);

  // Silent refresh on app load: a page reload keeps the session via the HttpOnly cookie.
  // StrictMode-safe: per-instance `active` + refreshAccessToken single-flight guarantee
  // exactly one /auth/refresh and that `applySession`/`loading` resolution still runs.
  useEffect(() => {
    let active = true;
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
    setOnAuthFailure(clearAuth);
    setNavigateToLogin((to) => navigate(to, { replace: true }));
    return () => {
      setOnAuthFailure(null);
      setNavigateToLogin(null);
    };
  }, [clearAuth, navigate]);

  const login = useCallback(
    async (email, password) => {
      const data = await authApi.login(email, password);
      applySession(data);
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
    try {
      await authApi.logout();
    } finally {
      clearAuth();
    }
  }, [clearAuth]);

  const value = {
    user: state.user,
    accessToken: state.accessToken, // in memory only
    loading: state.loading,
    isAuthenticated: state.isAuthenticated,
    login,
    signup,
    logout,
  };

  return <AuthContext.Provider value={value}>{children}</AuthContext.Provider>;
}

export function useAuth() {
  const ctx = useContext(AuthContext);
  if (!ctx) throw new Error("useAuth must be used within an <AuthProvider>.");
  return ctx;
}

export default AuthContext;
