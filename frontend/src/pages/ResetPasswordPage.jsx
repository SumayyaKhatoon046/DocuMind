import { Lock } from "lucide-react";
import { useState } from "react";
import { Link } from "react-router-dom";
import { submitResetPassword } from "../auth/formFlows.js";
import { useUrlToken } from "../auth/useUrlToken.js";
import AuthCard from "../components/auth/AuthCard.jsx";
import {
  errorPanelClass,
  fieldErrorClass,
  hintClass,
  inlineLinkClass,
  inputClass,
  labelClass,
  linkClass,
  primaryButtonClass,
  successPanelClass,
} from "../components/auth/authStyles.js";
import { resetPassword } from "../services/auth.js";

// POST /auth/reset-password with the token from the URL fragment (#token=...), or the
// legacy query parameter (?token=...) during the transition. The token is stripped from
// the address bar before submission.
export default function ResetPasswordPage() {
  const token = useUrlToken();

  const [password, setPassword] = useState("");
  const [passwordConfirm, setPasswordConfirm] = useState("");
  const [errors, setErrors] = useState({});
  const [serverError, setServerError] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [done, setDone] = useState(false);
  const [doneMessage, setDoneMessage] = useState("");

  const missingToken = token.trim() === "";

  async function onSubmit(event) {
    event.preventDefault();
    setServerError("");
    setSubmitting(true);
    try {
      const res = await submitResetPassword({ values: { token, password, passwordConfirm }, resetPassword });
      if (res.ok) {
        setDone(true);
        setDoneMessage(res.message || "Password changed. Sign in again with your new password.");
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
      title="Choose a new password"
      subtitle="Pick a strong password you haven't used before."
      footer={
        <Link to="/login" className={linkClass}>
          Back to sign in
        </Link>
      }
    >
      {done ? (
        <p role="status" className={successPanelClass} aria-live="polite">
          {doneMessage}{" "}
          <Link to="/login" className={inlineLinkClass}>
            Sign in
          </Link>
        </p>
      ) : (
        <form onSubmit={onSubmit} noValidate className="space-y-5">
          {missingToken && (
            <p role="alert" className={errorPanelClass}>
              This password reset link is invalid. Request a new one from{" "}
              <Link to="/forgot-password" className={inlineLinkClass}>
                Forgot password
              </Link>
              .
            </p>
          )}
          {serverError && (
            <p role="alert" className={errorPanelClass}>
              {serverError}
            </p>
          )}

          <div>
            <label htmlFor="reset-password" className={labelClass}>
              New password
            </label>
            <input
              id="reset-password"
              name="password"
              type="password"
              autoComplete="new-password"
              required
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              aria-invalid={Boolean(errors.password)}
              aria-describedby={errors.password ? "reset-password-error" : "reset-password-hint"}
              disabled={submitting || missingToken}
              className={inputClass}
            />
            <p id="reset-password-hint" className={hintClass}>
              At least 12 characters (up to 128).
            </p>
            {errors.password && (
              <p id="reset-password-error" className={fieldErrorClass}>
                {errors.password}
              </p>
            )}
          </div>

          <div>
            <label htmlFor="reset-password-confirm" className={labelClass}>
              Confirm new password
            </label>
            <input
              id="reset-password-confirm"
              name="passwordConfirm"
              type="password"
              autoComplete="new-password"
              required
              value={passwordConfirm}
              onChange={(e) => setPasswordConfirm(e.target.value)}
              aria-invalid={Boolean(errors.passwordConfirm)}
              aria-describedby={errors.passwordConfirm ? "reset-password-confirm-error" : undefined}
              disabled={submitting || missingToken}
              className={inputClass}
            />
            {errors.passwordConfirm && (
              <p id="reset-password-confirm-error" className={fieldErrorClass}>
                {errors.passwordConfirm}
              </p>
            )}
          </div>

          {errors.token && (
            <p role="alert" className={fieldErrorClass}>
              {errors.token}
            </p>
          )}

          <button type="submit" disabled={submitting || missingToken} className={primaryButtonClass}>
            {submitting ? "Saving…" : "Set new password"}
          </button>
        </form>
      )}
    </AuthCard>
  );
}
