import { CircleAlert, CircleCheck, LoaderCircle } from "lucide-react";

const ICONS = {
  ok: { Icon: CircleCheck, color: "text-[#8FD3B6]", ring: "border-[#3E6B57] bg-[#123A2F]" },
  warn: { Icon: CircleAlert, color: "text-gold", ring: "border-gold/30 bg-gold/10" },
  error: { Icon: CircleAlert, color: "text-[#F3B4A8]", ring: "border-[#7A3B33] bg-[#2A1512]" },
  loading: { Icon: LoaderCircle, color: "text-gold animate-spin", ring: "border-home-border bg-elevated" },
};

export default function StatusRow({ label, value, tone = "ok", hint }) {
  const { Icon, color, ring } = ICONS[tone];
  return (
    <div className="flex items-start gap-3 py-2.5">
      <span
        className={`mt-0.5 flex h-8 w-8 shrink-0 items-center justify-center rounded-lg border ${ring}`}
      >
        <Icon className={`h-4 w-4 ${color}`} aria-hidden="true" />
      </span>
      <div className="min-w-0">
        <p className="text-xs font-semibold uppercase tracking-wide text-home-muted">{label}</p>
        <p className="break-words text-sm font-medium text-home-text">{value}</p>
        {hint && <p className="mt-1 text-sm leading-relaxed text-home-muted">{hint}</p>}
      </div>
    </div>
  );
}
