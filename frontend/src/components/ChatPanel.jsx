import { useEffect, useRef, useState } from "react";
import { LoaderCircle, MessageSquare, SendHorizontal } from "lucide-react";
import MessageBubble from "./MessageBubble.jsx";
import useChat from "../hooks/useChat.js";
import { MAX_QUESTION_LENGTH } from "../utils/chatErrors.js";

const isBusy = (d) => d.status === "uploaded" || d.status === "processing";

// Chat box for asking questions about the uploaded documents.
export default function ChatPanel({ documents, documentsLoading }) {
  const { messages, sending, ask, retry } = useChat();
  const [draft, setDraft] = useState("");
  const listRef = useRef(null);
  const inputRef = useRef(null);
  const wasSending = useRef(false);

  const readyCount = documents.filter((d) => d.status === "ready").length;
  const processing = documents.some(isBusy);
  const noDocs = !documentsLoading && readyCount === 0;
  const inputDisabled = sending || noDocs || documentsLoading;

  // Keep the newest message in view.
  useEffect(() => {
    const el = listRef.current;
    if (el) el.scrollTop = el.scrollHeight;
  }, [messages, sending]);

  // Give the keyboard back to the text box after an answer arrives.
  useEffect(() => {
    if (wasSending.current && !sending) inputRef.current?.focus();
    wasSending.current = sending;
  }, [sending]);

  function submit() {
    if (inputDisabled || !draft.trim()) return;
    ask(draft);
    setDraft("");
  }

  function onKeyDown(e) {
    // Enter sends, Shift+Enter adds a new line. isComposing: don't send while an IME
    // (Chinese/Japanese/Korean keyboards) is still choosing characters.
    if (e.key === "Enter" && !e.shiftKey && !e.nativeEvent.isComposing) {
      e.preventDefault();
      submit();
    }
  }

  const nearLimit = draft.length > MAX_QUESTION_LENGTH * 0.8;
  let emptyHint = "Ask a question about your documents. Answers come with the sources they were based on.";
  if (noDocs) {
    emptyHint = processing
      ? "Your documents are still being processed. You can ask questions as soon as they are ready."
      : "Upload a PDF or DOCX file above to start asking questions.";
  }

  let documentStatus = "Checking documents…";
  if (!documentsLoading) {
    if (processing) documentStatus = "Processing…";
    else if (readyCount === 0) documentStatus = "No documents ready";
    else if (readyCount === 1) documentStatus = "1 document ready";
    else documentStatus = `${readyCount} documents ready`;
  }

  return (
    <section
      aria-labelledby="chat-title"
      className="flex min-w-0 flex-col overflow-hidden rounded-2xl border border-home-border/70 bg-surface/70 shadow-[0_24px_70px_-32px_rgba(0,0,0,0.85)]"
    >
      <div className="flex flex-wrap items-center justify-between gap-3 border-b border-home-border/70 bg-card/50 px-5 py-4 sm:px-6">
        <div className="flex items-center gap-3">
          <span className="flex h-11 w-11 shrink-0 items-center justify-center rounded-xl border border-gold/30 bg-gold/10 text-gold">
            <MessageSquare className="h-5 w-5" aria-hidden="true" />
          </span>
          <div className="min-w-0">
            <h2 id="chat-title" className="font-serif text-2xl tracking-tight text-home-text">
              Ask your documents
            </h2>
            <p className="text-sm text-home-muted">Grounded answers with the sources they came from.</p>
          </div>
        </div>
        <span className="inline-flex items-center gap-2 rounded-full border border-home-border bg-bg/50 px-3 py-1 text-xs font-semibold text-home-muted">
          <span
            className={`h-1.5 w-1.5 rounded-full ${
              processing ? "bg-gold" : readyCount > 0 ? "bg-[#8FD3B6]" : "bg-home-muted/60"
            }`}
            aria-hidden="true"
          />
          {documentStatus}
        </span>
      </div>

      <div
        ref={listRef}
        role="log"
        aria-live="polite"
        aria-relevant="additions"
        aria-label="Conversation"
        tabIndex={0}
        className="chat-scroll h-[clamp(22rem,56vh,40rem)] overflow-y-auto px-4 py-5 sm:px-6"
      >
        {messages.length === 0 && !sending && (
          <div className="flex h-full flex-col items-center justify-center px-4 text-center">
            <span className="flex h-14 w-14 items-center justify-center rounded-2xl border border-home-border bg-card text-gold">
              <MessageSquare className="h-6 w-6" aria-hidden="true" />
            </span>
            <p className="mt-4 max-w-md text-sm leading-relaxed text-home-muted sm:text-base">{emptyHint}</p>
          </div>
        )}

        <ul className="space-y-4 sm:space-y-5">
          {messages.map((m) => (
            <MessageBubble key={m.id} message={m} onRetry={retry} disabled={sending} />
          ))}
          {sending && (
            <li className="flex justify-start">
              <p
                role="status"
                className="flex items-center gap-2 rounded-2xl rounded-bl-md border border-home-border bg-card px-4 py-2.5 text-sm text-home-muted"
              >
                <LoaderCircle className="h-4 w-4 animate-spin text-gold" aria-hidden="true" />
                Searching your documents…
              </p>
            </li>
          )}
        </ul>
      </div>

      <div className="border-t border-home-border/70 bg-card/60 p-3 sm:p-4">
        {noDocs && messages.length > 0 && (
          <p className="mb-2 text-sm text-home-muted">{emptyHint}</p>
        )}
        <label htmlFor="chat-input" className="sr-only">Your question</label>
        <div className="flex flex-col gap-2 sm:flex-row sm:items-end">
          <textarea
            id="chat-input"
            ref={inputRef}
            rows={2}
            value={draft}
            maxLength={MAX_QUESTION_LENGTH}
            disabled={inputDisabled}
            onChange={(e) => setDraft(e.target.value)}
            onKeyDown={onKeyDown}
            placeholder={noDocs ? "Upload a document first" : "Type your question. Enter to send, Shift+Enter for a new line."}
            className="min-h-[3.5rem] min-w-0 flex-1 resize-none rounded-xl border border-home-border bg-bg/70 px-4 py-3 text-home-text placeholder:text-home-muted/70 transition-colors focus:border-gold/70 focus:outline-none focus:ring-2 focus:ring-gold/20 disabled:cursor-not-allowed disabled:opacity-60"
          />
          <button
            type="button"
            onClick={submit}
            disabled={inputDisabled || !draft.trim()}
            className="inline-flex w-full items-center justify-center gap-2 rounded-xl bg-gold px-5 py-3 text-sm font-semibold text-bg transition-colors hover:bg-gold-hi disabled:cursor-not-allowed disabled:opacity-50 sm:w-auto"
          >
            <SendHorizontal className="h-4 w-4" aria-hidden="true" />
            Send
          </button>
        </div>
        {nearLimit && (
          <p className="mt-1 text-right text-xs text-home-muted" aria-live="polite">
            {draft.length} / {MAX_QUESTION_LENGTH}
          </p>
        )}
      </div>
    </section>
  );
}
