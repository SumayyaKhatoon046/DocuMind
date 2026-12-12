// Shared class names for the DocuMind authentication pages (Dark Teal + Champagne Gold).
// Kept in one module so Login, Signup, Forgot/Reset Password, and Verify Email stay visually consistent.

export const labelClass = "block text-sm font-medium text-home-text";

export const inputClass =
  "mt-1.5 w-full rounded-lg border border-home-border bg-bg/60 px-3.5 py-2.5 text-base text-home-text placeholder:text-home-muted/60 transition-colors focus:border-gold/70 focus:outline-none focus:ring-2 focus:ring-gold/20 disabled:cursor-not-allowed disabled:opacity-60 sm:text-sm";

export const fieldErrorClass = "mt-1.5 text-sm text-[#F3B4A8]";

export const hintClass = "mt-1.5 text-xs text-home-muted";

export const primaryButtonClass =
  "inline-flex w-full items-center justify-center gap-2 rounded-lg bg-gold px-4 py-2.5 text-sm font-semibold text-bg transition-colors hover:bg-gold-hi disabled:cursor-not-allowed disabled:opacity-50";

export const linkClass =
  "font-medium text-gold underline decoration-gold/40 underline-offset-4 transition-colors hover:text-gold-hi hover:decoration-gold";

// Link that inherits the colour of the panel it sits in (success / error states).
export const inlineLinkClass = "font-medium underline underline-offset-4";

export const errorPanelClass =
  "rounded-lg border border-[#7A3B33] bg-[#2A1512] px-3.5 py-2.5 text-sm leading-relaxed text-[#F3B4A8]";

export const successPanelClass =
  "rounded-lg border border-[#3E6B57] bg-[#123A2F] px-3.5 py-2.5 text-sm leading-relaxed text-[#A9E3C8]";

// Informational notice (for example a session that ended elsewhere).
export const noticePanelClass =
  "rounded-lg border border-gold/30 bg-gold/10 px-3.5 py-2.5 text-sm leading-relaxed text-gold";
