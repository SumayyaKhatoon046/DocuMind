import { Link } from "react-router-dom";
import { useAuth } from "../auth/AuthContext.jsx";
import ChatPanel from "../components/ChatPanel.jsx";
import DocumentList from "../components/DocumentList.jsx";
import Logo from "../components/Logo.jsx";
import LogoutButton from "../components/LogoutButton.jsx";
import UploadDropzone from "../components/UploadDropzone.jsx";
import WakingBanner from "../components/WakingBanner.jsx";
import useDocuments from "../hooks/useDocuments.js";

const cardShadow = "shadow-[0_24px_70px_-32px_rgba(0,0,0,0.85)]";

export default function ChatPage() {
  const { user } = useAuth();
  const docs = useDocuments();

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
            <Link
              to="/account"
              className="rounded-lg border border-home-border bg-transparent px-4 py-2 text-sm font-semibold text-home-text transition-colors hover:border-gold hover:bg-elevated hover:text-gold"
            >
              Account
            </Link>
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

      </div>
    </main>
  );
}
