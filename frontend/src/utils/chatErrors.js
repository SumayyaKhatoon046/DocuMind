import { errorMessage } from "../services/api.js";

// Must match MAX_QUESTION_LENGTH in backend/.env (default 1000). The backend is the one that
// really enforces it; this constant only lets the text box warn people earlier.
export const MAX_QUESTION_LENGTH = 1000;

// Backend error code -> friendly sentence. Codes come from {"error": {"code": ...}}.
const MESSAGES = {
  MISSING_SESSION_ID: "Your browser session is missing. Reload the page and try again.",
  INVALID_SESSION_ID: "Your browser session is not valid. Reload the page and try again.",
  NO_DOCUMENTS: "You have no documents to search yet. Upload a PDF or DOCX file first.",
  DOCUMENTS_NOT_READY: "Your documents are still being processed. Try again in a moment.",
  INDEX_INTEGRITY_FAILED:
    "Your saved documents failed a safety check, so they were not used. Delete them and upload them again.",
  EMBEDDING_DIMENSION_MISMATCH:
    "Your saved documents were created with different server settings. Delete them and upload them again.",
  EMBEDDING_NOT_CONFIGURED: "The server is not set up to use the AI service yet (missing API key).",
  AI_TIMEOUT: "The AI took too long to answer. Please try again.",
  AI_RATE_LIMITED: "The AI service is busy right now. Wait a moment and try again.",
  AI_AUTH_FAILED: "The server could not log in to the AI service. The administrator needs to check the API key.",
  AI_MODEL_NOT_FOUND: "The AI model is not available. The administrator needs to check the model name.",
  AI_SERVICE_ERROR: "The AI service is unavailable right now. Please try again.",
  AI_EMPTY_RESPONSE: "The AI returned an empty answer. Please try again.",
  AI_RESPONSE_BLOCKED: "The AI declined to answer this question. Try rephrasing it.",
  PAYLOAD_TOO_LARGE: "That question is too large to send.",
  VALIDATION_ERROR: "The question could not be sent. Please try again.",
  INTERNAL_ERROR: "Something went wrong on the server. Please try again.",
};

// Errors where simply asking again can work.
const RETRYABLE = new Set([
  "DOCUMENTS_NOT_READY",
  "RATE_LIMITED",
  "AI_TIMEOUT",
  "AI_RATE_LIMITED",
  "AI_SERVICE_ERROR",
  "AI_EMPTY_RESPONSE",
  "INTERNAL_ERROR",
]);

const codeOf = (err) => err?.response?.data?.error?.code;

export function chatErrorMessage(err) {
  const code = codeOf(err);
  // The backend's own text is already specific for a bad question ("too long (1200 characters)").
  if (code === "INVALID_QUESTION") return err.response.data.error.message;
  if (code && MESSAGES[code]) return MESSAGES[code];
  return errorMessage(err); // network problems, timeouts, unknown codes
}

export function isRetryable(err) {
  const code = codeOf(err);
  if (code) return RETRYABLE.has(code);
  return true; // no response at all (network down / client timeout): worth trying again
}
