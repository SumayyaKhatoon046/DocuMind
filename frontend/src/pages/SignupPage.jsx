import { ShieldCheck } from "lucide-react";
import { useState } from "react";
import { Link, Navigate, useNavigate } from "react-router-dom";
import { useAuth } from "../auth/AuthContext.jsx";
import { submitSignup } from "../auth/formFlows.js";
import AuthCard from "../components/auth/AuthCard.jsx";
import {
  errorPanelClass,
  fieldErrorClass,
  hintClass,
  inputClass,
  labelClass,
  linkClass,
  primaryButtonClass,
} from "../components/auth/authStyles.js";

export default function SignupPage() {
  const { signup, isAuthenticated, loading } = useAuth();
  const navigate = useNavigate();

  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [passwordConfirm, setPasswordConfirm] = useState("");
  const [errors, setErrors] = useState({});
  const [serverError, setServerError] = useState("");
  const [submitting, setSubmitting] = useState(false);

  // Authenticated user shouldn't see the signup form. Keep this AFTER all hooks: returning
  // earlier would change the number of hooks between renders and break the Rules of Hooks.
  if (!loading && isAuthenticated) return <Navigate to="/chat" replace />;

  async function onSubmit(event) {
    event.preventDefault();
    setServerError("");
    setSubmitting(true);
    try {
      const res = await submitSignup({ values: { email, password, passwordConfirm }, signup });
      if (res.ok) {
        // Email is not verified yet; go verify, then sign in.
        navigate("/verify-email", { state: { email: res.email } });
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
      icon={ShieldCheck}
      title="Create your account"
      subtitle="Set up your private document workspace."
      footer={
        <>
          Already have an account?{" "}
          <Link to="/login" className={linkClass}>
            Sign in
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
          <label htmlFor="signup-email" className={labelClass}>
            Email
          </label>
          <input
            id="signup-email"
            name="email"
            type="email"
            autoComplete="email"
            required
            value={email}
            onChange={(e) => setEmail(e.target.value)}
            aria-invalid={Boolean(errors.email)}
            aria-describedby={errors.email ? "signup-email-error" : undefined}
            disabled={submitting}
            className={inputClass}
          />
          {errors.email && (
            <p id="signup-email-error" className={fieldErrorClass}>
              {errors.email}
            </p>
          )}
        </div>

        <div>
          <label htmlFor="signup-password" className={labelClass}>
            Password
          </label>
          <input
            id="signup-password"
            name="password"
            type="password"
            autoComplete="new-password"
            required
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            aria-invalid={Boolean(errors.password)}
            aria-describedby={errors.password ? "signup-password-error" : "signup-password-hint"}
            disabled={submitting}
            className={inputClass}
          />
          <p id="signup-password-hint" className={hintClass}>
            At least 12 characters (up to 128).
          </p>
          {errors.password && (
            <p id="signup-password-error" className={fieldErrorClass}>
              {errors.password}
            </p>
          )}
        </div>

        <div>
          <label htmlFor="signup-password-confirm" className={labelClass}>
            Confirm password
          </label>
          <input
            id="signup-password-confirm"
            name="passwordConfirm"
            type="password"
            autoComplete="new-password"
            required
            value={passwordConfirm}
            onChange={(e) => setPasswordConfirm(e.target.value)}
            aria-invalid={Boolean(errors.passwordConfirm)}
            aria-describedby={errors.passwordConfirm ? "signup-password-confirm-error" : undefined}
            disabled={submitting}
            className={inputClass}
          />
          {errors.passwordConfirm && (
            <p id="signup-password-confirm-error" className={fieldErrorClass}>
              {errors.passwordConfirm}
            </p>
          )}
        </div>

        <button type="submit" disabled={submitting} className={primaryButtonClass}>
          {submitting ? "Creating account…" : "Create account"}
        </button>
      </form>
    </AuthCard>
  );
}
