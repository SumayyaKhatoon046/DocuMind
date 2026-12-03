// Reusable DocuMind logo. `variant="home"` = Champagne Gold on Dark Teal.
export default function Logo({ variant = "home", className = "" }) {
  const mark = variant === "home" ? "var(--color-gold)" : "currentColor";
  const text = variant === "home" ? "var(--color-home-text)" : "currentColor";
  return (
    <span className={`inline-flex items-center gap-2 ${className}`}>
      <svg width="28" height="28" viewBox="0 0 32 32" aria-hidden="true" className="shrink-0">
        <rect x="2" y="2" width="28" height="28" rx="7" fill={mark} opacity="0.12" />
        <path d="M9 8h9l5 5v11a2 2 0 0 1-2 2H9a2 2 0 0 1-2-2V10a2 2 0 0 1 2-2Z" fill="none" stroke={mark} strokeWidth="1.6" />
        <path d="M18 8v5h5" fill="none" stroke={mark} strokeWidth="1.6" />
        <circle cx="13" cy="17" r="1.6" fill={mark} />
        <circle cx="19" cy="17" r="1.6" fill={mark} />
        <path d="M13 21c1.2 1.1 4.8 1.1 6 0" fill="none" stroke={mark} strokeWidth="1.4" strokeLinecap="round" />
      </svg>
      <span className="font-serif text-xl tracking-tight" style={{ color: text }}>DocuMind</span>
    </span>
  );
}
