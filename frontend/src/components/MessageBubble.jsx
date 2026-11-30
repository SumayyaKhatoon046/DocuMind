import { CircleAlert, RotateCw } from "lucide-react";
import SourceList from "./SourceList.jsx";

// One chat message. Text is rendered as plain text (never as HTML or markdown).
export default function MessageBubble({ message, onRetry, disabled }) {
  if (message.role === "user") {
    return (
      <li className="flex justify-end">
        <div className="max-w-[85%] bg-ink px-4 py-2 text-paper">
          <p className="whitespace-pre-wrap break-words">{message.text}</p>
        </div>
      </li>
    );
  }

  if (message.role === "error") {
    return (
      <li className="flex justify-start">
        <div role="alert" className="max-w-[85%] border border-brick bg-white px-4 py-2 text-brick">
          <p className="flex items-start gap-2 break-words">
            <CircleAlert className="mt-0.5 h-5 w-5 shrink-0" aria-hidden="true" />
            <span>{message.text}</span>
          </p>
          {message.retryable && (
            <button
              type="button"
              onClick={() => onRetry(message)}
              disabled={disabled}
              className="mt-2 inline-flex items-center gap-1.5 border border-brick px-3 py-1 text-sm hover:bg-brick hover:text-paper disabled:opacity-50"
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
      <div className="max-w-[90%] border border-line bg-white px-4 py-3">
        <p className="sr-only">DocuMind answered:</p>
        <p className="whitespace-pre-wrap break-words">{message.text}</p>
        <SourceList sources={message.sources} />
      </div>
    </li>
  );
}
