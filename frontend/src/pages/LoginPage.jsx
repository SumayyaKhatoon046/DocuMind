import { Lock } from "lucide-react";
import { useEffect, useState } from "react";
import { Link, Navigate, useLocation, useNavigate } from "react-router-dom";
import { useAuth } from "../auth/AuthContext.jsx";
import { submitLogin, submitMfaLogin, submitMfaRecoveryLogin } from "../auth/formFlows.js";
import AuthCard from "../components/auth/AuthCard.jsx";
import {
  errorPanelClass,
  fieldErrorClass,
  inputClass,
  labelClass,
  linkClass,
  noticePanelClass,
  primaryButtonClass,
} from "../components/auth/authStyles.js";
import { postLoginRedirect } from "../protectedRoute.js";

export default function LoginPage() {
  const {
    login,
    completeMfaLogin,
    completeMfaRecoveryLogin,
    isAuthenticated,
    loading,
    authNotice: contextAuthNotice,
    clearAuthNotice,
  } = useAuth();
  const navigate = useNavigate();
  const location = useLocation();
  const from = location.state?.from;
  const navigationNotice = location.state?.authNotice;

  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [mfaToken, setMfaToken] = useState(null);
  const [mfaCode, setMfaCode] = useState("");
  const [mfaMode, setMfaMode] = useState("totp"); // "totp" | "recovery"
  const [recoveryCode, setRecoveryCode] = useState("");
  const [errors, setErrors] = useState({});
  const [serverError, setServerError] = useState("");
  const [submitting, setSubmitting] = useState(false);
  // Capture the notice once per mount (navigation state first, then the context-held
  // one-shot notice), then consume the context copy so it cannot reappear later.
  const [displayedNotice] = useState(() => navigationNotice ?? contextAuthNotice ?? null);
  useEffect(() => {
    if (contextAuthNotice) clearAuthNotice();
  }, [contextAuthNotice, clearAuthNotice]);

  // Authenticated user shouldn't see the login form. Keep this AFTER all hooks: returning
  // earlier would change the number of hooks between renders and break the Rules of Hooks.
  if (!loading && isAuthenticated) {
    return <Navigate to={postLoginRedirect(location.state, "/chat")} replace />;
  }

  async function onSubmit(event) {
    event.preventDefault();
    // Enter pressed in the MFA code field submits the surrounding form; route it
    // to the second-factor handler once a challenge is in flight.
    if (mfaToken) {
      if (mfaMode === "recovery") {
        await onRecoverySubmit(event);
      } else {
        await onMfaSubmit(event);
      }
      return;
    }
    setServerError("");
    setSubmitting(true);
    try {
      const res = await submitLogin({ values: { email, password }, login, from });
      if (res.ok) {
        navigate(res.redirect, { replace: true });
        return;
      }
      if (res.mfaRequired) {
        setMfaToken(res.mfaToken);
        setErrors({});
        return;
      }
      setErrors(res.errors || {});
      if (res.serverError) setServerError(res.serverError);
    } finally {
      setSubmitting(false);
    }
  }

  async function onMfaSubmit(event) {
    event.preventDefault();
    setServerError("");
    setSubmitting(true);
    try {
      const res = await submitMfaLogin({
        values: { code: mfaCode },
        completeMfaLogin,
        mfaToken,
        from,
      });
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

  async function onRecoverySubmit(event) {
    event.preventDefault();
    setServerError("");
    setSubmitting(true);
    try {
      const res = await submitMfaRecoveryLogin({
        values: { recoveryCode },
        completeMfaRecoveryLogin,
        mfaToken,
        from,
      });
      if (res.ok) {
        navigate(res.redirect, {
          replace: true,
          state: res.mfaReenrollmentRequired
            ? {
                authNotice:
                  "You signed in with a recovery code, which turned off two-factor authentication. Please re-enable it in the account settings below.",
              }
            : undefined,
        });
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
        {displayedNotice && (
          <p role="status" className={noticePanelClass}>
            {displayedNotice}
          </p>
        )}
        {serverError && (
          <p role="alert" className={errorPanelClass}>
            {serverError}
          </p>
        )}

        {mfaToken && (
          <div className="rounded-xl border border-gold/30 bg-gold/10 px-4 py-3">
            <p role="status" className="text-sm text-home-text">
              {mfaMode === "recovery"
                ? "Password accepted. Enter one of your recovery codes to finish signing in. This turns two-factor authentication off, so you will be asked to set it up again."
                : "Password accepted. Enter the 6-digit code from your authenticator app to finish signing in."}
            </p>
            <div className="mt-3 flex gap-2" role="group" aria-label="Second-factor method">
              <button
                type="button"
                aria-pressed={mfaMode === "totp"}
                onClick={() => { setMfaMode("totp"); setErrors({}); }}
                disabled={submitting}
                className={`${linkClass} border px-3 py-1.5 ${mfaMode === "totp" ? "border-gold text-home-text" : ""}`}
              >
                Authenticator code
              </button>
              <button
                type="button"
                aria-pressed={mfaMode === "recovery"}
                onClick={() => { setMfaMode("recovery"); setErrors({}); }}
                disabled={submitting}
                className={`${linkClass} border px-3 py-1.5 ${mfaMode === "recovery" ? "border-gold text-home-text" : ""}`}
              >
                Recovery code
              </button>
            </div>
            {mfaMode === "recovery" ? (
              <div className="mt-3">
                <label htmlFor="login-mfa-recovery-code" className={labelClass}>
                  Recovery code
                </label>
                <input
                  id="login-mfa-recovery-code"
                  name="recoveryCode"
                  type="text"
                  autoComplete="off"
                  placeholder="XXXX-XXXX-XXXX-XXXX"
                  value={recoveryCode}
                  onChange={(e) => setRecoveryCode(e.target.value)}
                  aria-invalid={Boolean(errors.recoveryCode)}
                  aria-describedby={errors.recoveryCode ? "login-mfa-recovery-code-error" : undefined}
                  disabled={submitting}
                  className={inputClass}
                />
                {errors.recoveryCode && (
                  <p id="login-mfa-recovery-code-error" className={fieldErrorClass}>
                    {errors.recoveryCode}
                  </p>
                )}
              </div>
            ) : (
              <div className="mt-3">
                <label htmlFor="login-mfa-code" className={labelClass}>
                  Two-factor code
                </label>
                <input
                  id="login-mfa-code"
                  name="code"
                  type="text"
                  inputMode="numeric"
                  autoComplete="one-time-code"
                  value={mfaCode}
                  onChange={(e) => setMfaCode(e.target.value)}
                  aria-invalid={Boolean(errors.code)}
                  aria-describedby={errors.code ? "login-mfa-code-error" : undefined}
                  disabled={submitting}
                  className={inputClass}
                />
                {errors.code && (
                  <p id="login-mfa-code-error" className={fieldErrorClass}>
                    {errors.code}
                  </p>
                )}
              </div>
            )}
            <button
              type="button"
              onClick={mfaMode === "recovery" ? onRecoverySubmit : onMfaSubmit}
              disabled={submitting}
              className={`${primaryButtonClass} mt-3 w-full`}
            >
              {submitting ? "Verifying…" : mfaMode === "recovery" ? "Sign in with recovery code" : "Verify code"}
            </button>
          </div>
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
