import { useState } from "react";
import { CircleAlert, CircleCheck, FileText, LoaderCircle, Trash2 } from "lucide-react";
import { formatBytes } from "../utils/files.js";

const STATUS = {
  uploaded: { label: "Uploaded", Icon: LoaderCircle, color: "text-ink-soft animate-spin" },
  processing: { label: "Processing…", Icon: LoaderCircle, color: "text-ink-soft animate-spin" },
  ready: { label: "Ready", Icon: CircleCheck, color: "text-teal" },
  failed: { label: "Failed", Icon: CircleAlert, color: "text-brick" },
};

function Row({ doc, onDelete }) {
  const [confirming, setConfirming] = useState(false);
  const { label, Icon, color } = STATUS[doc.status] ?? STATUS.failed;

  return (
    <li className="flex flex-wrap items-start gap-x-3 gap-y-2 border-b border-line py-3 last:border-b-0">
      <FileText className="mt-0.5 h-5 w-5 shrink-0 text-ink-soft" aria-hidden="true" />
      <div className="min-w-0 flex-1 basis-40">
        <p className="break-words font-medium">{doc.filename}</p>
        <p className="flex items-center gap-1.5 text-sm text-ink-soft">
          <Icon className={`h-4 w-4 ${color}`} aria-hidden="true" />
          <span>{label}</span>
          <span aria-hidden="true">·</span>
          <span>{doc.file_type.toUpperCase()}, {formatBytes(doc.size_bytes)}</span>
          {doc.status === "ready" && <span>, {doc.chunk_count} chunks</span>}
        </p>
        {doc.status === "failed" && doc.error && (
          <p role="alert" className="mt-1 text-sm text-brick">{doc.error}</p>
        )}
      </div>

      {confirming ? (
        <div className="flex shrink-0 flex-wrap items-center gap-2 text-sm">
          <span>Delete?</span>
          <button type="button" onClick={() => onDelete(doc.document_id)} className="border border-brick px-2 py-1 text-brick hover:bg-brick hover:text-paper">
            Yes, delete
          </button>
          <button type="button" onClick={() => setConfirming(false)} className="border border-ink px-2 py-1 hover:bg-ink hover:text-paper">
            Cancel
          </button>
        </div>
      ) : (
        <button
          type="button"
          onClick={() => setConfirming(true)}
          aria-label={`Delete ${doc.filename}`}
          className="shrink-0 p-1 text-ink-soft hover:text-brick"
        >
          <Trash2 className="h-5 w-5" aria-hidden="true" />
        </button>
      )}
    </li>
  );
}

export default function DocumentList({ documents, loading, error, onDelete }) {
  if (loading) return <p className="py-3 text-sm text-ink-soft">Loading your documents…</p>;
  if (error) return <p role="alert" className="py-3 text-sm text-brick">{error}</p>;
  if (documents.length === 0) {
    return <p className="py-3 text-sm text-ink-soft">No documents yet. Upload one to get started.</p>;
  }
  return (
    <ul>
      {documents.map((doc) => (
        <Row key={doc.document_id} doc={doc} onDelete={onDelete} />
      ))}
    </ul>
  );
}
