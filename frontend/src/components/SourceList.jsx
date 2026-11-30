import { ChevronRight, FileText } from "lucide-react";
import { citationLabel } from "../utils/citations.js";

// Citations under an AI answer. Each source can be opened to read the excerpt Gemini was given.
// The page is only shown when the backend sent one (DOCX files have no real pages).
export default function SourceList({ sources }) {
  if (!sources || sources.length === 0) return null;
  return (
    <div className="mt-3 border-t border-line pt-2">
      <p className="text-xs font-medium uppercase tracking-wide text-ink-soft">Sources</p>
      <ul className="mt-1">
        {sources.map((s, i) => (
          <li key={`${s.document_id}-${s.page ?? s.section ?? "x"}-${i}`}>
            <details className="group">
              <summary className="flex cursor-pointer list-none items-start gap-2 py-1 text-sm [&::-webkit-details-marker]:hidden">
                <ChevronRight
                  className="mt-0.5 h-4 w-4 shrink-0 text-ink-soft transition-transform group-open:rotate-90"
                  aria-hidden="true"
                />
                <FileText className="mt-0.5 h-4 w-4 shrink-0 text-ink-soft" aria-hidden="true" />
                <span className="min-w-0 break-words">
                  <span>{citationLabel(s)}</span>
                </span>
              </summary>
              {/* React escapes this text, so document content can never run as HTML. */}
              <blockquote className="mb-2 ml-10 border-l-2 border-line pl-3 text-sm text-ink-soft break-words">
                {s.snippet}
              </blockquote>
            </details>
          </li>
        ))}
      </ul>
    </div>
  );
}
