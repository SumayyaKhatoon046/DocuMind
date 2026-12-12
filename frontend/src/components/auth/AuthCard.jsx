import { Link } from "react-router-dom";
import Logo from "../Logo.jsx";

// Shared shell for the authentication pages: Dark Teal background, a centered premium
// card, a gold icon badge, and an optional footer link row.
export default function AuthCard({ icon: Icon, title, subtitle, children, footer, wide = false }) {
  return (
    <main id="main-content" tabIndex={-1} className="auth-dark">
      <div className="mx-auto flex min-h-screen w-full max-w-6xl flex-col items-center justify-center px-4 py-10 sm:px-6 sm:py-14">
        <Link to="/" aria-label="DocuMind home" className="rounded-lg transition-opacity hover:opacity-80">
          <Logo variant="home" />
        </Link>

        <section
          className={`mt-7 w-full rounded-2xl border border-home-border bg-card p-6 shadow-[0_30px_80px_-36px_rgba(0,0,0,0.9)] sm:p-8 ${
            wide ? "max-w-lg" : "max-w-md"
          }`}
        >
          <div className="flex flex-col items-center text-center">
            {Icon && (
              <span className="flex h-12 w-12 items-center justify-center rounded-xl border border-gold/30 bg-gold/10 text-gold">
                <Icon className="h-5 w-5" aria-hidden="true" />
              </span>
            )}
            <h1 className="mt-4 font-serif text-2xl tracking-tight text-home-text sm:text-3xl">{title}</h1>
            {subtitle && <p className="mt-2 max-w-sm text-sm leading-relaxed text-home-muted">{subtitle}</p>}
          </div>

          <div className="mt-7">{children}</div>
        </section>

        {footer && <div className="mt-6 text-center text-sm text-home-muted">{footer}</div>}
      </div>
    </main>
  );
}
