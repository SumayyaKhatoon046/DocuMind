import { useSyncExternalStore } from "react";
import { LoaderCircle } from "lucide-react";
import { wake } from "../services/api.js";

// Shown only while the backend is waking up (free hosting sleeps when idle).
export default function WakingBanner() {
  const waking = useSyncExternalStore(wake.subscribe, wake.isWaking);
  if (!waking) return null;
  return (
    <div role="status" className="mt-6 flex items-start gap-3 border border-amber bg-white/60 px-5 py-4">
      <LoaderCircle className="mt-0.5 h-5 w-5 shrink-0 animate-spin text-amber" aria-hidden="true" />
      <div className="min-w-0 text-sm">
        <p className="font-medium">The server is waking up…</p>
        <p className="mt-1 text-ink-soft">
          Free hosting goes to sleep when nobody uses it. This can take up to a minute. Your request
          will continue automatically. After a restart, documents you uploaded earlier may need to be
          uploaded again.
        </p>
      </div>
    </div>
  );
}
