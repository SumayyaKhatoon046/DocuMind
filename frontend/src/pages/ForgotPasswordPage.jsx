import { Mail } from "lucide-react";
import { useState } from "react";
import { Link } from "react-router-dom";
import { submitForgotPassword } from "../auth/formFlows.js";
import AuthCard from "../components/auth/AuthCard.jsx";
import {
  errorPanelClass,
  fieldErrorClass,
  inputClass,
  labelClass,
  linkClass,
  primaryButtonClass,
  successPanelClass,
} from "../components/auth/authStyles.js";
import { requestPasswordReset } from "../services/auth.js";

export default function ForgotPasswordPage() {
  const [email, setEmail] = useState("");
  const [errors, setErrors] = useState({});
  const [serverError, setServerError] = useState("");
  const [done, setDone] = useState(false);
  const [submitting, setSubmitting] = useState(false);

  async function onSubmit(event) {
    event.preventDefault();
    setServerError("");
    setSubmitting(true);
    try {
      const res = await submitForgotPassword({ values: { email }, requestPasswordReset });
      if (res.ok) {
        setDone(true);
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
      icon={Mail}
      title="Reset your password"
      subtitle="Enter your email and we'll prepare a reset link."
      footer={
        <Link to="/login" className={linkClass}>
          Back to sign in
        </Link>
      }
    >
      {done ? (
        // Non-committal: identical whether or not the account exists (no user-enumeration).
        <p role="status" className={successPanelClass} aria-live="polite">
          If that account exists, a reset link has been prepared. Check your email.
        </p>
      ) : (
        <form onSubmit={onSubmit} noValidate className="space-y-5">
          {serverError && (
            <p role="alert" className={errorPanelClass}>
              {serverError}
            </p>
          )}
          <div>
            <label htmlFor="forgot-email" className={labelClass}>
              Email
            </label>
            <input
              id="forgot-email"
              name="email"
              type="email"
              autoComplete="email"
              required
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              aria-invalid={Boolean(errors.email)}
              aria-describedby={errors.email ? "forgot-email-error" : undefined}
              disabled={submitting}
              className={inputClass}
            />
            {errors.email && (
              <p id="forgot-email-error" className={fieldErrorClass}>
                {errors.email}
              </p>
            )}
          </div>
          <button type="submit" disabled={submitting} className={primaryButtonClass}>
            {submitting ? "Sending…" : "Send reset link"}
          </button>
        </form>
      )}
    </AuthCard>
  );
}
