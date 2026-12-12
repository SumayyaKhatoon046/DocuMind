import { useState } from "react";
import { useNavigate } from "react-router-dom";
import { useAuth } from "../auth/AuthContext.jsx";

// Minimal logout control: POST /auth/logout, clear in-memory auth, go to /login.
export default function LogoutButton({ className = "", children = "Log out" }) {
  const { logout } = useAuth();
  const navigate = useNavigate();
  const [busy, setBusy] = useState(false);

  async function onClick() {
    setBusy(true);
    try {
      const result = await logout();
      navigate("/login", {
        replace: true,
        state: result?.ok === false ? { authNotice: result.notice } : undefined,
      });
    } finally {
      setBusy(false);
    }
  }

  return (
    <button
      type="button"
      onClick={onClick}
      disabled={busy}
      aria-label="Log out"
      className={`inline-flex items-center gap-2 border border-ink px-4 py-2 text-sm font-medium hover:bg-ink hover:text-paper disabled:opacity-50 ${className}`}
    >
      {busy ? "Signing out…" : children}
    </button>
  );
}
