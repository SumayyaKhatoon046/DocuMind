import { LoaderCircle, Mail } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { Link, useLocation } from "react-router-dom";
import { checkVerifyToken } from "../auth/formFlows.js";
import { serverErrorMessage } from "../auth/formFlows.js";
import { useUrlToken } from "../auth/useUrlToken.js";
import AuthCard from "../components/auth/AuthCard.jsx";
import {
  errorPanelClass,
  inlineLinkClass,
  inputClass,
  labelClass,
  linkClass,
  primaryButtonClass,
  successPanelClass,
} from "../components/auth/authStyles.js";
import { resendVerification, verifyEmail } from "../services/auth.js";

// POST /auth/verify-email with the token from the URL fragment (#token=...), or the legacy
// query parameter (?token=...) during the transition. The token is stripped from the
// address bar before the request resolves.
// Backend supports POST /auth/resend-verification (by email); offered here.
export default function VerifyEmailPage() {
  const token = useUrlToken();
  const location = useLocation();
  const initialEmail = location.state?.email || "";

  const [status, setStatus] = useState("idle"); // idle | verifying | success | error | invalid
  const [message, setMessage] = useState("");
  const [email, setEmail] = useState(initialEmail);
  const [resendState, setResendState] = useState({ sending: false, message: "", error: "" });

  // P2: StrictMode-safe. `verifyEmail(token)` runs AT MOST ONCE (it's single-use
  // server-side); the shared promise is awaited by both StrictMode passes; per-instance
  // `active`; a success is not clobbered by a duplicate second call.
  const verifyPromiseRef = useRef(null);
  useEffect(() => {
    let active = true;
    const check = checkVerifyToken(token);
    if (!check.valid) {
      setStatus("invalid");
      setMessage("This verification link is invalid. Request a new one below.");
      return () => {
        active = false;
      };
    }
    setStatus("verifying");
    if (!verifyPromiseRef.current) {
      verifyPromiseRef.current = verifyEmail(token).then(
        (data) => ({ ok: true, data }),
        (err) => ({ ok: false, err })
      );
    }
    verifyPromiseRef.current.then((result) => {
      if (!active) return;
      if (result.ok) {
        setStatus("success");
        setMessage(result.data?.message || "Email verified. You can now sign in.");
      } else {
        setStatus("error");
        setMessage(serverErrorMessage(result.err, "This verification link is invalid or has expired. Request a new one below."));
      }
    });
    return () => {
      active = false;
    };
  }, [token]);

  async function onResend(event) {
    event.preventDefault();
    setResendState({ sending: true, message: "", error: "" });
    try {
      const data = await resendVerification(email.trim());
      setResendState({ sending: false, message: data?.message || "If that account needs verification, a new link has been prepared.", error: "" });
    } catch (err) {
      setResendState({ sending: false, message: "", error: serverErrorMessage(err, "Could not resend. Please try again.") });
    }
  }

  return (
    <AuthCard
      icon={Mail}
      title="Verify your email"
      subtitle="Confirm your address to finish setting up your DocuMind account."
      wide
      footer={
        <Link to="/login" className={linkClass}>
          Back to sign in
        </Link>
      }
    >
      <div aria-live="polite" className="space-y-3">
        {status === "verifying" && (
          <div
            role="status"
            className="flex items-center gap-3 rounded-lg border border-home-border bg-elevated/60 px-3.5 py-2.5 text-sm text-home-muted"
          >
            <LoaderCircle className="h-4 w-4 shrink-0 animate-spin text-gold" aria-hidden="true" />
            Verifying your email…
          </div>
        )}
        {status === "success" && (
          <p role="status" className={successPanelClass}>
            {message}{" "}
            <Link to="/login" className={inlineLinkClass}>
              Sign in
            </Link>
          </p>
        )}
        {(status === "error" || status === "invalid") && (
          <p role="alert" className={errorPanelClass}>
            {message}
          </p>
        )}
      </div>

      <section
        aria-labelledby="resend-title"
        className="mt-8 rounded-xl border border-home-border/70 bg-elevated/50 p-4 sm:p-5"
      >
        <h2 id="resend-title" className="text-base font-semibold text-home-text">
          Need a new link?
        </h2>
        <form onSubmit={onResend} noValidate className="mt-4 space-y-3">
          <div>
            <label htmlFor="resend-email" className={labelClass}>
              Email
            </label>
            <input
              id="resend-email"
              name="email"
              type="email"
              autoComplete="email"
              required
              value={email}
              onChange={(e) => setEmail(e.target.value)}
              disabled={resendState.sending}
              className={inputClass}
            />
          </div>
          <button
            type="submit"
            disabled={resendState.sending || !email.trim()}
            className={`${primaryButtonClass} sm:w-auto`}
          >
            {resendState.sending ? "Sending…" : "Resend verification email"}
          </button>
        </form>
        {resendState.message && (
          <p role="status" className="mt-3 text-sm text-[#A9E3C8]">
            {resendState.message}
          </p>
        )}
        {resendState.error && (
          <p role="alert" className="mt-3 text-sm text-[#F3B4A8]">
            {resendState.error}
          </p>
        )}
      </section>
    </AuthCard>
  );
}
