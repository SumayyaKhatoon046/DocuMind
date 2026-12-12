import { RefreshCw } from "lucide-react";
import { Link } from "react-router-dom";
import { useAuth } from "../auth/AuthContext.jsx";
import AccountPanel from "../components/AccountPanel.jsx";
import ChatPanel from "../components/ChatPanel.jsx";
import DocumentList from "../components/DocumentList.jsx";
import Logo from "../components/Logo.jsx";
import LogoutButton from "../components/LogoutButton.jsx";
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

const cardShadow = "shadow-[0_24px_70px_-32px_rgba(0,0,0,0.85)]";

export default function ChatPage() {
  const { user } = useAuth();
  const { status, data, error, check } = useHealth();
  const sessionId = useSession();
  const docs = useDocuments();
  const onRecheck = () =>
    recheck({ check, refresh: docs.refresh, hasListError: () => Boolean(docs.listError) });

  const integrity = data ? INTEGRITY_TEXT[data.index_integrity] ?? INTEGRITY_TEXT.key_invalid : null;

  return (
    <main id="main-content" tabIndex={-1} className="chat-dark">
      <div className="mx-auto w-full max-w-[1400px] px-4 py-6 sm:px-6 sm:py-9 lg:px-10 lg:py-12">
        <header className="flex flex-col gap-5 rounded-2xl border border-home-border/70 bg-surface/70 px-5 py-5 backdrop-blur sm:px-7 lg:flex-row lg:items-center lg:justify-between">
          <div className="flex items-center gap-4">
            <Link
              to="/"
              aria-label="DocuMind home"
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
            <LogoutButton className="rounded-lg! border-home-border! bg-transparent! px-4! py-2! text-sm! font-semibold! text-home-text! hover:border-gold! hover:bg-elevated! hover:text-gold!" />
          </div>
        </header>

        <section className="mt-9 max-w-3xl sm:mt-11">
          <p className="text-xs font-semibold uppercase tracking-[0.22em] text-gold">Document intelligence</p>
          <h1 className="mt-3 font-serif text-4xl tracking-tight text-home-text sm:text-5xl">DocuMind</h1>
          <p className="mt-3 text-base leading-relaxed text-home-muted sm:text-lg">
            Upload PDF or DOCX files and ask questions. Answers come from your documents and show the
            sources they were based on.
          </p>
        </section>

        <WakingBanner />

        <div className="mt-8 grid gap-6 lg:mt-10 lg:grid-cols-[minmax(0,23rem)_minmax(0,1fr)] lg:items-start xl:grid-cols-[minmax(0,24rem)_minmax(0,1fr)] xl:gap-8">
          <section
            aria-labelledby="docs-title"
            className={`rounded-2xl border border-home-border/70 bg-surface/60 p-5 sm:p-6 ${cardShadow}`}
          >
            <div>
              <p className="text-xs font-semibold uppercase tracking-[0.18em] text-gold">Library</p>
              <h2 id="docs-title" className="mt-1 font-serif text-2xl tracking-tight text-home-text">
                Your documents
              </h2>
            </div>
            <p className="mt-2 text-sm leading-relaxed text-home-muted">
              Documents may need re-uploading after the server restarts.
            </p>

            <div className="mt-5">
              <UploadDropzone onFiles={docs.upload} uploading={docs.uploading} progress={docs.progress} />
            </div>

            {docs.message && (
              <p
                role={docs.message.type === "error" ? "alert" : "status"}
                className={`mt-3 rounded-lg border px-3 py-2 text-sm ${
                  docs.message.type === "error"
                    ? "border-[#7A3B33] bg-[#2A1512] text-[#F3B4A8]"
                    : "border-gold/30 bg-gold/10 text-gold"
                }`}
              >
                {docs.message.text}
              </p>
            )}

            <div className="mt-5 rounded-xl border border-home-border/60 bg-bg/40 p-2 sm:p-3">
              <DocumentList
                documents={docs.documents}
                loading={docs.loading}
                error={docs.listError}
                onDelete={docs.remove}
              />
            </div>
          </section>

          <ChatPanel documents={docs.documents} documentsLoading={docs.loading} />
        </div>

        <section
          aria-labelledby="status-title"
          className="mt-8 rounded-2xl border border-home-border/60 bg-surface/40 px-5 py-4 sm:px-6"
        >
          <div className="flex flex-wrap items-center justify-between gap-3">
            <h2
              id="status-title"
              className="text-xs font-semibold uppercase tracking-[0.18em] text-home-muted"
            >
              System status
            </h2>
            <button
              type="button"
              onClick={onRecheck}
              className="inline-flex items-center gap-2 rounded-lg border border-home-border px-3 py-1.5 text-sm font-medium text-home-text transition-colors hover:border-gold hover:bg-elevated hover:text-gold"
            >
              <RefreshCw className="h-4 w-4" aria-hidden="true" />
              Check again
            </button>
          </div>

          <div className="mt-3 grid gap-x-8 sm:grid-cols-2">
            {status === "loading" && <StatusRow tone="loading" label="Backend" value="Checking…" />}
            {status === "error" && (
              <StatusRow tone="error" label="Backend" value="Not connected" hint={error} />
            )}
            {status === "ok" && (
              <>
                <StatusRow label="Backend" value={`Connected, version ${data.version}`} />
                <StatusRow
                  label="Index integrity"
                  value={integrity.value}
                  tone={integrity.tone}
                  hint={integrity.hint}
                />
              </>
            )}
            <StatusRow
              tone={API_BASE_URL ? "ok" : "error"}
              label="API address"
              value={API_BASE_URL || "Not set"}
              hint={API_BASE_URL ? undefined : "Set VITE_API_BASE_URL on the frontend host, then redeploy."}
            />
            <StatusRow tone="ok" label="Your session ID" value={sessionId} />
          </div>
        </section>

        <AccountPanel />
      </div>
    </main>
  );
}
