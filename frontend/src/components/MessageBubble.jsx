import { CircleAlert, RotateCw } from "lucide-react";
import SourceList from "./SourceList.jsx";

// One chat message. Text is rendered as plain text (never as HTML or markdown).
export default function MessageBubble({ message, onRetry, disabled }) {
  if (message.role === "user") {
    return (
      <li className="flex justify-end">
        <div className="max-w-[85%] rounded-2xl rounded-br-md border border-gold/25 bg-gold/10 px-4 py-3 text-home-text shadow-[0_14px_40px_-24px_rgba(0,0,0,0.9)]">
          <p className="whitespace-pre-wrap break-words leading-relaxed">{message.text}</p>
        </div>
      </li>
    );
  }

  if (message.role === "error") {
    return (
      <li className="flex justify-start">
        <div
          role="alert"
          className="max-w-[92%] rounded-2xl rounded-bl-md border border-[#7A3B33] bg-[#2A1512] px-4 py-3 text-[#F3B4A8]"
        >
          <p className="flex items-start gap-2 break-words leading-relaxed">
            <CircleAlert className="mt-0.5 h-5 w-5 shrink-0" aria-hidden="true" />
            <span>{message.text}</span>
          </p>
          {message.retryable && (
            <button
              type="button"
              onClick={() => onRetry(message)}
              disabled={disabled}
              className="mt-2 inline-flex items-center gap-1.5 rounded-lg border border-[#7A3B33] px-3 py-1.5 text-sm transition-colors hover:bg-[#7A3B33]/30 disabled:opacity-50"
            >
              <RotateCw className="h-4 w-4" aria-hidden="true" />
              Try again
            </button>
          )}
        </div>
      </li>
    );
  }

  // assistant
  return (
    <li className="flex justify-start">
      <div className="max-w-[92%] rounded-2xl rounded-bl-md border border-home-border bg-card px-4 py-3 text-home-text shadow-[0_14px_40px_-24px_rgba(0,0,0,0.9)] sm:max-w-[88%]">
        <p className="sr-only">DocuMind answered:</p>
        <p className="whitespace-pre-wrap break-words leading-relaxed">{message.text}</p>
        <SourceList sources={message.sources} />
      </div>
    </li>
  );
}
