import { Link } from "react-router-dom";
import { useAuth } from "../auth/AuthContext.jsx";
import AccountPanel from "../components/AccountPanel.jsx";
import Logo from "../components/Logo.jsx";
import LogoutButton from "../components/LogoutButton.jsx";

export default function AccountPage() {
  const { user } = useAuth();

  return (
    <main id="main-content" tabIndex={-1} className="chat-dark">
      <div className="mx-auto w-full max-w-[1400px] px-4 py-6 sm:px-6 sm:py-9 lg:px-10 lg:py-12">
        <header className="flex flex-col gap-5 rounded-2xl border border-home-border/70 bg-surface/70 px-5 py-5 backdrop-blur sm:px-7 lg:flex-row lg:items-center lg:justify-between">
          <div className="flex items-center gap-4">
            <Link
              to="/chat"
              aria-label="DocuMind chat"
              className="rounded-lg transition-opacity hover:opacity-80"
            >
              <Logo variant="home" />
            </Link>
            <span className="hidden h-9 w-px bg-home-border sm:block" aria-hidden="true" />
            <div className="hidden sm:block">
              <p className="text-xs font-semibold uppercase tracking-[0.18em] text-gold">Workspace</p>
              <p className="text-sm text-home-muted">Private document assistant</p>
            </div>
          </div>

          <div className="flex flex-wrap items-center justify-between gap-3 sm:justify-end">
            {user?.email && (
              <p className="min-w-0 text-sm text-home-muted">
                <span className="text-home-text/70">Signed in as </span>
                <span className="break-all font-medium text-home-text">{user.email}</span>
              </p>
            )}
            <Link
              to="/chat"
              className="rounded-lg border border-home-border bg-transparent px-4 py-2 text-sm font-semibold text-home-text transition-colors hover:border-gold hover:bg-elevated hover:text-gold"
            >
              Back to chat
            </Link>
            <LogoutButton className="rounded-lg! border-home-border! bg-transparent! px-4! py-2! text-sm! font-semibold! text-home-text! hover:border-gold! hover:bg-elevated! hover:text-gold!" />
          </div>
        </header>

        <section className="mt-9 max-w-3xl sm:mt-11">
          <p className="text-xs font-semibold uppercase tracking-[0.22em] text-gold">Workspace account</p>
          <h1 className="mt-3 font-serif text-4xl tracking-tight text-home-text sm:text-5xl">
            Account settings
          </h1>
          <p className="mt-3 text-base leading-relaxed text-home-muted sm:text-lg">
            Manage your active sessions, password, two-factor authentication, and account deletion.
          </p>
        </section>

        <AccountPanel />
      </div>
    </main>
  );
}
