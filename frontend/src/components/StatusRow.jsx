import { CircleAlert, CircleCheck, LoaderCircle } from "lucide-react";

const ICONS = {
  ok: { Icon: CircleCheck, color: "text-teal" },
  warn: { Icon: CircleAlert, color: "text-amber" },
  error: { Icon: CircleAlert, color: "text-brick" },
  loading: { Icon: LoaderCircle, color: "text-ink-soft animate-spin" },
};

export default function StatusRow({ label, value, tone = "ok", hint }) {
  const { Icon, color } = ICONS[tone];
  return (
    <div className="flex items-start gap-3 py-3 border-b border-line last:border-b-0">
      <Icon className={`mt-0.5 h-5 w-5 shrink-0 ${color}`} aria-hidden="true" />
      <div className="min-w-0">
        <p className="text-sm text-ink-soft">{label}</p>
        <p className="font-medium break-words">{value}</p>
        {hint && <p className="mt-1 text-sm text-ink-soft">{hint}</p>}
      </div>
    </div>
  );
}
