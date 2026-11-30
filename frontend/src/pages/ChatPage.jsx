import { RefreshCw } from "lucide-react";
import ChatPanel from "../components/ChatPanel.jsx";
import DocumentList from "../components/DocumentList.jsx";
import StatusRow from "../components/StatusRow.jsx";
import UploadDropzone from "../components/UploadDropzone.jsx";
import WakingBanner from "../components/WakingBanner.jsx";
import useDocuments from "../hooks/useDocuments.js";
import useHealth from "../hooks/useHealth.js";
import useSession from "../hooks/useSession.js";
import { API_BASE_URL } from "../services/api.js";
import { recheck } from "../utils/recheck.js";

const INTEGRITY_TEXT = {
  configured: { value: "Signing key configured", tone: "ok" },
  key_missing: {
    value: "INDEX_SIGNING_KEY is missing",
    tone: "warn",
    hint: "Set it in backend/.env (see README). Needed to upload documents and ask questions.",
  },
  key_invalid: {
    value: "INDEX_SIGNING_KEY is a placeholder or too short",
    tone: "warn",
    hint: "Generate a real key (see README) and restart the backend.",
  },
};

export default function ChatPage() {
  const { status, data, error, check } = useHealth();
  const sessionId = useSession();
  const docs = useDocuments();
  const onRecheck = () =>
    recheck({ check, refresh: docs.refresh, hasListError: () => Boolean(docs.listError) });

  const integrity = data ? INTEGRITY_TEXT[data.index_integrity] ?? INTEGRITY_TEXT.key_invalid : null;

  return (
    <main className="mx-auto max-w-3xl px-5 py-14">
      <h1 className="font-serif text-4xl tracking-tight">DocuMind</h1>
      <p className="mt-2 max-w-prose text-ink-soft">
        Upload PDF or DOCX files and ask questions. Answers come from your documents and show the
        sources they were based on.
      </p>

      <WakingBanner />

      <section aria-labelledby="docs-title" className="mt-10">
        <h2 id="docs-title" className="font-serif text-2xl tracking-tight">Your documents</h2>
        <p className="mt-1 text-sm text-ink-soft">
          Documents may need re-uploading after the server restarts.
        </p>
        <div className="mt-4">
          <UploadDropzone onFiles={docs.upload} uploading={docs.uploading} progress={docs.progress} />
        </div>
        {docs.message && (
          <p
            role={docs.message.type === "error" ? "alert" : "status"}
            className={`mt-3 text-sm ${docs.message.type === "error" ? "text-brick" : "text-teal"}`}
          >
            {docs.message.text}
          </p>
        )}
        <div className="mt-4 border border-line bg-white/60 px-5 py-2">
          <DocumentList
            documents={docs.documents}
            loading={docs.loading}
            error={docs.listError}
            onDelete={docs.remove}
          />
        </div>
      </section>

      <ChatPanel documents={docs.documents} documentsLoading={docs.loading} />

      <section aria-labelledby="status-title" className="mt-10 border border-line bg-white/60 px-5 py-2">
        <h2 id="status-title" className="sr-only">System status</h2>

        {status === "loading" && <StatusRow tone="loading" label="Backend" value="Checking…" />}
        {status === "error" && <StatusRow tone="error" label="Backend" value="Not connected" hint={error} />}
        {status === "ok" && (
          <>
            <StatusRow label="Backend" value={`Connected, version ${data.version}`} />
            <StatusRow label="Index integrity" value={integrity.value} tone={integrity.tone} hint={integrity.hint} />
          </>
        )}
        <StatusRow
          tone={API_BASE_URL ? "ok" : "error"}
          label="API address"
          value={API_BASE_URL || "Not set"}
          hint={API_BASE_URL ? undefined : "Set VITE_API_BASE_URL on the frontend host, then redeploy."}
        />
        <StatusRow tone="ok" label="Your session ID" value={sessionId} />
      </section>

      <button
        type="button"
        onClick={onRecheck}
        className="mt-6 inline-flex items-center gap-2 border border-ink px-4 py-2 text-sm font-medium hover:bg-ink hover:text-paper"
      >
        <RefreshCw className="h-4 w-4" aria-hidden="true" />
        Check again
      </button>
    </main>
  );
}
