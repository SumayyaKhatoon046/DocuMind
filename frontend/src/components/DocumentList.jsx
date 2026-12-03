import { useState } from "react";
import { CircleAlert, CircleCheck, FileText, LoaderCircle, Trash2 } from "lucide-react";
import { formatBytes } from "../utils/files.js";

const STATUS = {
  uploaded: {
    label: "Uploaded",
    Icon: LoaderCircle,
    color: "text-home-muted animate-spin",
    pill: "border-home-border bg-elevated text-home-muted",
  },
  processing: {
    label: "Processing…",
    Icon: LoaderCircle,
    color: "text-gold animate-spin",
    pill: "border-gold/30 bg-gold/10 text-gold",
  },
  ready: {
    label: "Ready",
    Icon: CircleCheck,
    color: "text-[#8FD3B6]",
    pill: "border-[#3E6B57] bg-[#123A2F] text-[#A9E3C8]",
  },
  failed: {
    label: "Failed",
    Icon: CircleAlert,
    color: "text-[#F3B4A8]",
    pill: "border-[#7A3B33] bg-[#2A1512] text-[#F3B4A8]",
  },
};

function Row({ doc, onDelete }) {
  const [confirming, setConfirming] = useState(false);
  const { label, Icon, color, pill } = STATUS[doc.status] ?? STATUS.failed;

  return (
    <li className="rounded-xl border border-home-border/50 bg-card/40 p-3 transition-colors hover:border-gold/30 hover:bg-elevated/40 sm:p-4">
      <div className="flex items-start gap-3">
        <span className="mt-0.5 flex h-10 w-10 shrink-0 items-center justify-center rounded-lg border border-home-border bg-elevated text-gold">
          <FileText className="h-5 w-5" aria-hidden="true" />
        </span>

        <div className="min-w-0 flex-1">
          <p className="break-words font-medium text-home-text">{doc.filename}</p>
          <div className="mt-2 flex flex-wrap items-center gap-x-2 gap-y-1 text-sm text-home-muted">
            <span
              className={`inline-flex items-center gap-1.5 rounded-full border px-2 py-0.5 text-xs font-medium ${pill}`}
            >
              <Icon className={`h-3.5 w-3.5 ${color}`} aria-hidden="true" />
              <span>{label}</span>
            </span>
            <span>{doc.file_type.toUpperCase()}</span>
            <span aria-hidden="true">·</span>
            <span>{formatBytes(doc.size_bytes)}</span>
            {doc.status === "ready" && (
              <>
                <span aria-hidden="true">·</span>
                <span>
                  {doc.chunk_count} {doc.chunk_count === 1 ? "chunk" : "chunks"}
                </span>
              </>
            )}
          </div>
          {doc.status === "failed" && doc.error && (
            <p role="alert" className="mt-2 rounded-lg border border-[#7A3B33] bg-[#2A1512] px-2.5 py-1.5 text-sm text-[#F3B4A8]">
              {doc.error}
            </p>
          )}
        </div>

        {confirming ? (
          <div className="flex shrink-0 flex-wrap items-center gap-2 text-sm">
            <span className="text-home-muted">Delete?</span>
            <button
              type="button"
              onClick={() => onDelete(doc.document_id)}
              className="rounded-md border border-[#7A3B33] px-2 py-1 text-[#F3B4A8] transition-colors hover:bg-[#7A3B33]/30"
            >
              Yes, delete
            </button>
            <button
              type="button"
              onClick={() => setConfirming(false)}
              className="rounded-md border border-home-border px-2 py-1 text-home-text transition-colors hover:bg-elevated"
            >
              Cancel
            </button>
          </div>
        ) : (
          <button
            type="button"
            onClick={() => setConfirming(true)}
            aria-label={`Delete ${doc.filename}`}
            className="shrink-0 rounded-lg p-1.5 text-home-muted transition-colors hover:bg-[#7A3B33]/20 hover:text-[#F3B4A8]"
          >
            <Trash2 className="h-5 w-5" aria-hidden="true" />
          </button>
        )}
      </div>
    </li>
  );
}

export default function DocumentList({ documents, loading, error, onDelete }) {
  if (loading) return <p className="px-1 py-3 text-sm text-home-muted">Loading your documents…</p>;
  if (error) return <p role="alert" className="px-1 py-3 text-sm text-[#F3B4A8]">{error}</p>;
  if (documents.length === 0) {
    return <p className="px-1 py-3 text-sm text-home-muted">No documents yet. Upload one to get started.</p>;
  }
  return (
    <ul className="space-y-2">
      {documents.map((doc) => (
        <Row key={doc.document_id} doc={doc} onDelete={onDelete} />
      ))}
    </ul>
  );
}
