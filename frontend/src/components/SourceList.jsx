import { ChevronRight, FileText } from "lucide-react";
import { citationLabel } from "../utils/citations.js";

// Citations under an AI answer. Each source can be opened to read the excerpt Gemini was given.
// The page is only shown when the backend sent one (DOCX files have no real pages).
export default function SourceList({ sources }) {
  if (!sources || sources.length === 0) return null;
  return (
    <div className="mt-4 border-t border-home-border/70 pt-3">
      <p className="text-xs font-semibold uppercase tracking-[0.16em] text-gold">Sources</p>
      <ul className="mt-1">
        {sources.map((s, i) => (
          <li key={`${s.document_id}-${s.page ?? s.section ?? "x"}-${i}`}>
            <details className="group">
              <summary className="flex cursor-pointer list-none items-start gap-2 rounded-lg px-1 py-1.5 text-sm text-home-text transition-colors hover:bg-elevated/50 [&::-webkit-details-marker]:hidden">
                <ChevronRight
                  className="mt-0.5 h-4 w-4 shrink-0 text-gold transition-transform group-open:rotate-90"
                  aria-hidden="true"
                />
                <FileText className="mt-0.5 h-4 w-4 shrink-0 text-home-muted" aria-hidden="true" />
                <span className="min-w-0 break-words">
                  <span>{citationLabel(s)}</span>
                </span>
              </summary>
              {/* React escapes this text, so document content can never run as HTML. */}
              <blockquote className="mb-2 ml-10 rounded-r-lg border-l-2 border-gold/40 bg-bg/40 py-2 pl-3 pr-2 text-sm leading-relaxed text-home-muted break-words">
                {s.snippet}
              </blockquote>
            </details>
          </li>
        ))}
      </ul>
    </div>
  );
}
