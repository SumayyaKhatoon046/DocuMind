import { Lock } from "lucide-react";
import { useState } from "react";
import { Link, Navigate, useLocation, useNavigate } from "react-router-dom";
import { useAuth } from "../auth/AuthContext.jsx";
import { submitLogin } from "../auth/formFlows.js";
import AuthCard from "../components/auth/AuthCard.jsx";
import {
  errorPanelClass,
  fieldErrorClass,
  inputClass,
  labelClass,
  linkClass,
  primaryButtonClass,
} from "../components/auth/authStyles.js";
import { postLoginRedirect } from "../protectedRoute.js";

export default function LoginPage() {
  const { login, isAuthenticated, loading } = useAuth();
  const navigate = useNavigate();
  const location = useLocation();
  const from = location.state?.from;

  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [errors, setErrors] = useState({});
  const [serverError, setServerError] = useState("");
  const [submitting, setSubmitting] = useState(false);

  // Authenticated user shouldn't see the login form. Keep this AFTER all hooks: returning
  // earlier would change the number of hooks between renders and break the Rules of Hooks.
  if (!loading && isAuthenticated) {
    return <Navigate to={postLoginRedirect(location.state, "/chat")} replace />;
  }

  async function onSubmit(event) {
    event.preventDefault();
    setServerError("");
    setSubmitting(true);
    try {
      const res = await submitLogin({ values: { email, password }, login, from });
      if (res.ok) {
        navigate(res.redirect, { replace: true });
        return;
      }
      setErrors(res.errors || {});
      if (res.serverError) setServerError(res.serverError);
    } finally {
      setSubmitting(false);
    }
  }

  return (
    <AuthCard
      icon={Lock}
      title="Sign in"
      subtitle="Welcome back to DocuMind."
      footer={
        <>
          No account?{" "}
          <Link to="/signup" className={linkClass}>
            Sign up
          </Link>
        </>
      }
    >
      <form onSubmit={onSubmit} noValidate className="space-y-5">
        {serverError && (
          <p role="alert" className={errorPanelClass}>
            {serverError}
          </p>
        )}

        <div>
          <label htmlFor="login-email" className={labelClass}>
            Email
          </label>
          <input
            id="login-email"
            name="email"
            type="email"
            autoComplete="email"
            required
            value={email}
            onChange={(e) => setEmail(e.target.value)}
            aria-invalid={Boolean(errors.email)}
            aria-describedby={errors.email ? "login-email-error" : undefined}
            disabled={submitting}
            className={inputClass}
          />
          {errors.email && (
            <p id="login-email-error" className={fieldErrorClass}>
              {errors.email}
            </p>
          )}
        </div>

        <div>
          <label htmlFor="login-password" className={labelClass}>
            Password
          </label>
          <input
            id="login-password"
            name="password"
            type="password"
            autoComplete="current-password"
            required
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            aria-invalid={Boolean(errors.password)}
            aria-describedby={errors.password ? "login-password-error" : undefined}
            disabled={submitting}
            className={inputClass}
          />
          {errors.password && (
            <p id="login-password-error" className={fieldErrorClass}>
              {errors.password}
            </p>
          )}
          <div className="mt-2 text-right text-sm">
            <Link to="/forgot-password" className={linkClass}>
              Forgot password?
            </Link>
          </div>
        </div>

        <button type="submit" disabled={submitting} className={primaryButtonClass}>
          {submitting ? "Signing in…" : "Sign in"}
        </button>
      </form>
    </AuthCard>
  );
}
