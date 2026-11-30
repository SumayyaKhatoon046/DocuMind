import { useEffect, useRef, useState } from "react";
import { LoaderCircle, SendHorizontal } from "lucide-react";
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

  return (
    <section aria-labelledby="chat-title" className="mt-10">
      <h2 id="chat-title" className="font-serif text-2xl tracking-tight">Ask your documents</h2>

      <div className="mt-4 border border-line bg-white/60">
        <div
          ref={listRef}
          role="log"
          aria-live="polite"
          aria-relevant="additions"
          aria-label="Conversation"
          tabIndex={0}
          className="h-[26rem] max-h-[60vh] overflow-y-auto px-4 py-4"
        >
          {messages.length === 0 && !sending && <p className="text-sm text-ink-soft">{emptyHint}</p>}
          <ul className="space-y-4">
            {messages.map((m) => (
              <MessageBubble key={m.id} message={m} onRetry={retry} disabled={sending} />
            ))}
            {sending && (
              <li className="flex justify-start">
                <p role="status" className="flex items-center gap-2 border border-line bg-white px-4 py-2 text-sm text-ink-soft">
                  <LoaderCircle className="h-4 w-4 animate-spin" aria-hidden="true" />
                  Searching your documents…
                </p>
              </li>
            )}
          </ul>
        </div>

        <div className="border-t border-line p-3">
          {noDocs && messages.length > 0 && (
            <p className="mb-2 text-sm text-ink-soft">{emptyHint}</p>
          )}
          <label htmlFor="chat-input" className="sr-only">Your question</label>
          <div className="flex items-end gap-2">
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
              className="min-h-[3.25rem] min-w-0 flex-1 resize-none border border-ink bg-white px-3 py-2 disabled:cursor-not-allowed disabled:bg-paper disabled:text-ink-soft"
            />
            <button
              type="button"
              onClick={submit}
              disabled={inputDisabled || !draft.trim()}
              className="inline-flex items-center gap-2 border border-ink bg-ink px-4 py-2 text-sm font-medium text-paper hover:bg-teal hover:border-teal disabled:cursor-not-allowed disabled:opacity-50"
            >
              <SendHorizontal className="h-4 w-4" aria-hidden="true" />
              Send
            </button>
          </div>
          {nearLimit && (
            <p className="mt-1 text-right text-xs text-ink-soft" aria-live="polite">
              {draft.length} / {MAX_QUESTION_LENGTH}
            </p>
          )}
        </div>
      </div>
    </section>
  );
}
