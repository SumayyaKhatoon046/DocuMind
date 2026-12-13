import { useCallback, useEffect, useState } from "react";
import { useLocation, useNavigate } from "react-router-dom";
import { useAuth } from "../auth/AuthContext.jsx";
import * as authApi from "../services/auth.js";
import { errorMessage } from "../services/api.js";
import { isUnauthorizedError } from "../services/refreshToken.js";

const inputClass =
  "w-full rounded-xl border border-home-border bg-bg/70 px-4 py-2.5 text-home-text placeholder:text-home-muted/70 focus:border-gold/70 focus:outline-none focus:ring-2 focus:ring-gold/20";
const primaryButton =
  "rounded-xl bg-gold px-4 py-2.5 text-sm font-semibold text-bg transition-colors hover:bg-gold-hi disabled:cursor-not-allowed disabled:opacity-50";
const secondaryButton =
  "rounded-xl border border-home-border px-4 py-2.5 text-sm font-semibold text-home-text transition-colors hover:border-gold hover:text-gold disabled:opacity-50";

function shortId(value) {
  return value ? `${value.slice(0, 8)}…` : "";
}

// Minimal account area: active sessions, sign out other devices, change password and
// account deletion. All server messages are shown as received, never as fake success.
export default function AccountPanel() {
  const { clearAuth } = useAuth();
  const navigate = useNavigate();
  const location = useLocation();
  const [sessions, setSessions] = useState([]);
  const [loading, setLoading] = useState(true);
  const [message, setMessage] = useState(() =>
    location.state?.authNotice ? { type: "success", text: location.state.authNotice } : null
  ); // { type: "success" | "error", text }
  const [busy, setBusy] = useState(false);
  const [currentPassword, setCurrentPassword] = useState("");
  const [newPassword, setNewPassword] = useState("");
  const [deletePassword, setDeletePassword] = useState("");
  const [confirmingDelete, setConfirmingDelete] = useState(false);
  const [mfaEnabled, setMfaEnabled] = useState(false);
  const [mfaEnroll, setMfaEnroll] = useState(null); // { secret, otpauth_uri } while confirming
  const [mfaCode, setMfaCode] = useState("");
  const [mfaDisablePassword, setMfaDisablePassword] = useState("");
  const [recoveryCodesRemaining, setRecoveryCodesRemaining] = useState(0);
  const [codesToShow, setCodesToShow] = useState(null); // plaintext codes, shown once only
  const [regenPassword, setRegenPassword] = useState("");
  const [regenCode, setRegenCode] = useState("");

  const loadSessions = useCallback(async () => {
    try {
      const data = await authApi.listSessions();
      setSessions(data?.sessions ?? []);
    } catch (err) {
      setMessage({ type: "error", text: errorMessage(err) });
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    loadSessions();
  }, [loadSessions]);

  useEffect(() => {
    let active = true;
    authApi
      .getMfaStatus()
      .then((data) => {
        if (active) {
          setMfaEnabled(Boolean(data?.enabled));
          setRecoveryCodesRemaining(Number(data?.recovery_codes_remaining ?? 0));
        }
      })
      .catch(() => {
        // Status is advisory here; the server stays authoritative on every MFA action.
      });
    return () => {
      active = false;
    };
  }, []);

  async function startMfaEnroll() {
    setBusy(true);
    setMessage(null);
    try {
      const data = await authApi.enrollMfa();
      setMfaEnroll(data);
      setMfaCode("");
      setMessage({
        type: "success",
        text: "Add the secret to your authenticator app, then confirm with a code.",
      });
    } catch (err) {
      setMessage({ type: "error", text: errorMessage(err) });
    } finally {
      setBusy(false);
    }
  }

  async function confirmMfaEnroll(event) {
    event.preventDefault();
    setBusy(true);
    setMessage(null);
    try {
      const data = await authApi.confirmMfa(mfaCode.trim());
      setMfaEnabled(true);
      setMfaEnroll(null);
      setMfaCode("");
      const codes = Array.isArray(data?.recovery_codes) ? data.recovery_codes : [];
      setCodesToShow(codes.length ? codes : null);
      setRecoveryCodesRemaining(codes.length);
      setMessage({
        type: "success",
        text: codes.length
          ? `${data?.message ?? "Two-factor authentication enabled."} Save your recovery codes somewhere safe now — they are shown only once.`
          : (data?.message ?? "Two-factor authentication enabled."),
      });
    } catch (err) {
      setMessage({ type: "error", text: errorMessage(err) });
    } finally {
      setBusy(false);
    }
  }

  async function disableMfaNow(event) {
    event.preventDefault();
    setBusy(true);
    setMessage(null);
    try {
      const data = await authApi.disableMfa(mfaDisablePassword, mfaCode.trim());
      setMfaEnabled(false);
      setRecoveryCodesRemaining(0);
      setCodesToShow(null);
      setMfaDisablePassword("");
      setMfaCode("");
      setMessage({ type: "success", text: data?.message ?? "Two-factor authentication disabled." });
    } catch (err) {
      setMessage({ type: "error", text: errorMessage(err) });
    } finally {
      setBusy(false);
    }
  }

  async function regenerateCodesNow(event) {
    event.preventDefault();
    setBusy(true);
    setMessage(null);
    try {
      const data = await authApi.regenerateRecoveryCodes(regenPassword, regenCode.trim());
      const codes = Array.isArray(data?.recovery_codes) ? data.recovery_codes : [];
      setCodesToShow(codes.length ? codes : null);
      setRecoveryCodesRemaining(codes.length);
      setRegenPassword("");
      setRegenCode("");
      setMessage({
        type: "success",
        text: codes.length
          ? "New recovery codes issued — your previous codes no longer work. Save the new codes now; they are shown only once."
          : (data?.message ?? "Recovery codes regenerated."),
      });
    } catch (err) {
      setMessage({ type: "error", text: errorMessage(err) });
    } finally {
      setBusy(false);
    }
  }

  async function signOutOthers() {
    setBusy(true);
    setMessage(null);
    try {
      const data = await authApi.revokeOtherSessions();
      setMessage({ type: "success", text: data?.message ?? "Other sessions signed out." });
      await loadSessions();
    } catch (err) {
      setMessage({ type: "error", text: errorMessage(err) });
    } finally {
      setBusy(false);
    }
  }

  async function signOutSession(sessionId) {
    setBusy(true);
    setMessage(null);
    try {
      const data = await authApi.revokeSession(sessionId);
      setMessage({ type: "success", text: data?.message ?? "Session signed out." });
      await loadSessions();
    } catch (err) {
      setMessage({ type: "error", text: errorMessage(err) });
    } finally {
      setBusy(false);
    }
  }

  async function onChangePassword(event) {
    event.preventDefault();
    setBusy(true);
    setMessage(null);
    try {
      const data = await authApi.changePassword(currentPassword, newPassword);
      setCurrentPassword("");
      setNewPassword("");
      setMessage({ type: "success", text: data?.message ?? "Password changed." });
      await loadSessions();
    } catch (err) {
      setMessage({ type: "error", text: errorMessage(err) });
    } finally {
      setBusy(false);
    }
  }

  async function onDeleteAccount() {
    setBusy(true);
    setMessage(null);
    try {
      const data = await authApi.deleteAccount(deletePassword);
      clearAuth(data?.message ?? "Your account was deleted.");
      navigate("/login", {
        replace: true,
        state: { authNotice: data?.message ?? "Your account was deleted." },
      });
    } catch (err) {
      if (isUnauthorizedError(err)) {
        clearAuth("Your session has expired. Please sign in again.");
        navigate("/login", {
          replace: true,
          state: { authNotice: "Your session has expired. Please sign in again." },
        });
        return;
      }
      setMessage({ type: "error", text: errorMessage(err) });
      setConfirmingDelete(false);
    } finally {
      setBusy(false);
    }
  }

  return (
    <section
      aria-labelledby="account-title"
      className="mt-8 rounded-2xl border border-home-border/60 bg-surface/40 px-5 py-4 sm:px-6"
    >
      <h2
        id="account-title"
        className="text-xs font-semibold uppercase tracking-[0.18em] text-home-muted"
      >
        Account
      </h2>

      {message && (
        <p
          role={message.type === "error" ? "alert" : "status"}
          className={`mt-3 rounded-lg border px-3 py-2 text-sm ${
            message.type === "error"
              ? "border-[#7A3B33] bg-[#2A1512] text-[#F3B4A8]"
              : "border-gold/30 bg-gold/10 text-gold"
          }`}
        >
          {message.text}
        </p>
      )}

      <div className="mt-4 grid gap-6 lg:grid-cols-3">
        <div>
          <h3 className="font-serif text-lg text-home-text">Active sessions</h3>
          {loading ? (
            <p className="mt-2 text-sm text-home-muted">Loading sessions…</p>
          ) : (
            <ul className="mt-2 space-y-2 text-sm">
              {sessions.map((session) => (
                <li
                  key={session.id}
                  className="flex items-center justify-between gap-2 rounded-lg border border-home-border/60 bg-bg/40 px-3 py-2"
                >
                  <div className="min-w-0">
                    <span className="font-mono text-home-text">{shortId(session.id)}</span>
                    {session.current && (
                      <span className="ml-2 rounded-full border border-gold/30 bg-gold/10 px-2 py-0.5 text-xs text-gold">
                        This device
                      </span>
                    )}
                    <p className="mt-1 text-xs text-home-muted">
                      Expires {session.expires_at ? new Date(session.expires_at).toLocaleDateString() : "?"}
                    </p>
                  </div>
                  {!session.current && (
                    <button
                      type="button"
                      onClick={() => signOutSession(session.id)}
                      disabled={busy}
                      className="shrink-0 rounded-lg border border-home-border px-2.5 py-1 text-xs font-semibold text-home-text transition-colors hover:border-gold hover:text-gold disabled:opacity-50"
                    >
                      Sign out
                    </button>
                  )}
                </li>
              ))}
            </ul>
          )}
          <button
            type="button"
            onClick={signOutOthers}
            disabled={busy || loading}
            className={`${secondaryButton} mt-3 w-full`}
          >
            Sign out other devices
          </button>
        </div>

        <form onSubmit={onChangePassword}>
          <h3 className="font-serif text-lg text-home-text">Change password</h3>
          <label htmlFor="current-password" className="mt-2 block text-sm text-home-muted">
            Current password
          </label>
          <input
            id="current-password"
            type="password"
            autoComplete="current-password"
            value={currentPassword}
            onChange={(event) => setCurrentPassword(event.target.value)}
            className={`${inputClass} mt-1`}
            required
          />
          <label htmlFor="new-password" className="mt-3 block text-sm text-home-muted">
            New password
          </label>
          <input
            id="new-password"
            type="password"
            autoComplete="new-password"
            value={newPassword}
            onChange={(event) => setNewPassword(event.target.value)}
            className={`${inputClass} mt-1`}
            required
          />
          <button type="submit" disabled={busy} className={`${primaryButton} mt-3 w-full`}>
            Change password
          </button>
        </form>

        <div>
          <h3 className="font-serif text-lg text-home-text">Two-factor authentication</h3>
          {codesToShow && codesToShow.length > 0 && (
            <div role="status" className="mt-3 rounded-xl border border-gold/40 bg-bg/60 px-4 py-3">
              <p className="text-sm font-semibold text-home-text">
                Save your recovery codes now — shown only once:
              </p>
              <ul className="mt-2 grid grid-cols-2 gap-1 font-mono text-xs text-home-text">
                {codesToShow.map((code) => (
                  <li key={code}>{code}</li>
                ))}
              </ul>
              <p className="mt-2 text-sm text-home-muted">
                Store them somewhere safe and private. Each code works once; using one
                turns two-factor authentication off until you set it up again.
              </p>
              <button
                type="button"
                onClick={() => setCodesToShow(null)}
                className={`${secondaryButton} mt-3 w-full`}
              >
                I have saved them
              </button>
            </div>
          )}
          {mfaEnabled ? (
            <>
            <form onSubmit={disableMfaNow}>
              <p className="mt-2 text-sm leading-relaxed text-home-muted">
                Enabled. Signing in will ask for a code from your authenticator app after
                your password. To turn it off, confirm your password and a current code.
              </p>
              <label htmlFor="mfa-disable-password" className="mt-2 block text-sm text-home-muted">
                Password
              </label>
              <input
                id="mfa-disable-password"
                type="password"
                autoComplete="current-password"
                value={mfaDisablePassword}
                onChange={(event) => setMfaDisablePassword(event.target.value)}
                className={`${inputClass} mt-1`}
                required
              />
              <label htmlFor="mfa-disable-code" className="mt-2 block text-sm text-home-muted">
                Current code
              </label>
              <input
                id="mfa-disable-code"
                type="text"
                inputMode="numeric"
                autoComplete="one-time-code"
                value={mfaCode}
                onChange={(event) => setMfaCode(event.target.value)}
                className={`${inputClass} mt-1`}
                required
              />
              <button type="submit" disabled={busy} className={`${secondaryButton} mt-3 w-full`}>
                Disable two-factor authentication
              </button>
            </form>
            <form onSubmit={regenerateCodesNow} className="mt-5">
              <p className="text-sm leading-relaxed text-home-muted">
                Recovery codes remaining:{" "}
                <span className="font-semibold text-home-text">{recoveryCodesRemaining}</span>
              </p>
              {recoveryCodesRemaining <= 2 && (
                <p role="alert" className="mt-1 text-sm text-home-text">
                  You are almost out of recovery codes. Generate a fresh set now so you
                  are not locked out if you lose your authenticator app.
                </p>
              )}
              <label htmlFor="mfa-regen-password" className="mt-2 block text-sm text-home-muted">
                Password
              </label>
              <input
                id="mfa-regen-password"
                type="password"
                autoComplete="current-password"
                value={regenPassword}
                onChange={(event) => setRegenPassword(event.target.value)}
                className={`${inputClass} mt-1`}
                required
              />
              <label htmlFor="mfa-regen-code" className="mt-2 block text-sm text-home-muted">
                Current code
              </label>
              <input
                id="mfa-regen-code"
                type="text"
                inputMode="numeric"
                autoComplete="one-time-code"
                value={regenCode}
                onChange={(event) => setRegenCode(event.target.value)}
                className={`${inputClass} mt-1`}
                required
              />
              <button type="submit" disabled={busy} className={`${secondaryButton} mt-3 w-full`}>
                Generate new recovery codes
              </button>
            </form>
            </>
          ) : mfaEnroll ? (
            <form onSubmit={confirmMfaEnroll}>
              <p className="mt-2 text-sm leading-relaxed text-home-muted">
                Add this secret to your authenticator app (or scan the otpauth URI), then
                enter a current code to finish enabling it:
              </p>
              <p className="mt-2 break-all rounded-lg bg-bg/60 px-3 py-2 font-mono text-xs text-home-text">
                {mfaEnroll.secret}
              </p>
              <p className="mt-2 break-all rounded-lg bg-bg/60 px-3 py-2 font-mono text-xs text-home-muted">
                {mfaEnroll.otpauth_uri}
              </p>
              <label htmlFor="mfa-confirm-code" className="mt-2 block text-sm text-home-muted">
                Code from your app
              </label>
              <input
                id="mfa-confirm-code"
                type="text"
                inputMode="numeric"
                autoComplete="one-time-code"
                value={mfaCode}
                onChange={(event) => setMfaCode(event.target.value)}
                className={`${inputClass} mt-1`}
                required
              />
              <button type="submit" disabled={busy || !mfaCode.trim()} className={`${primaryButton} mt-3 w-full`}>
                Confirm and enable
              </button>
            </form>
          ) : (
            <>
              <p className="mt-2 text-sm leading-relaxed text-home-muted">
                Optional: after your password, signing in will also require a 6-digit code
                from an authenticator app.
              </p>
              <button
                type="button"
                onClick={startMfaEnroll}
                disabled={busy}
                className={`${secondaryButton} mt-3 w-full`}
              >
                Set up two-factor authentication
              </button>
            </>
          )}
        </div>

        <div>
          <h3 className="font-serif text-lg text-home-text">Delete account</h3>
          <p className="mt-2 text-sm leading-relaxed text-home-muted">
            Delete all your documents first. This permanently removes your account and signs
            every device out.
          </p>
          <label htmlFor="delete-password" className="mt-2 block text-sm text-home-muted">
            Password
          </label>
          <input
            id="delete-password"
            type="password"
            autoComplete="current-password"
            value={deletePassword}
            onChange={(event) => setDeletePassword(event.target.value)}
            className={`${inputClass} mt-1`}
          />
          {confirmingDelete ? (
            <div className="mt-3 flex flex-wrap gap-2">
              <button
                type="button"
                onClick={onDeleteAccount}
                disabled={busy || !deletePassword}
                className="rounded-xl border border-[#7A3B33] px-4 py-2.5 text-sm font-semibold text-[#F3B4A8] hover:bg-[#7A3B33]/30 disabled:opacity-50"
              >
                Yes, delete my account
              </button>
              <button
                type="button"
                onClick={() => setConfirmingDelete(false)}
                className={secondaryButton}
              >
                Cancel
              </button>
            </div>
          ) : (
            <button
              type="button"
              onClick={() => setConfirmingDelete(true)}
              disabled={busy || !deletePassword}
              className={`${secondaryButton} mt-3 w-full`}
            >
              Delete account
            </button>
          )}
        </div>
      </div>
    </section>
  );
}
