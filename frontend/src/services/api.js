import axios from "axios";
import { getSessionId } from "../utils/session.js";
import { getAccessToken } from "./authToken.js";
import { createWakeController } from "./wake.js";

// Vite copies VITE_API_BASE_URL into the built files WHILE BUILDING. Changing it on the host
// therefore needs a new build (a redeploy); restarting is not enough.
// The localhost fallback exists for `npm run dev` ONLY. A production build has no fallback,
// so a forgotten setting shows a clear message instead of silently calling localhost.
const configured = (import.meta.env.VITE_API_BASE_URL || "").trim().replace(/\/+$/, "");
const baseURL = configured || (import.meta.env.DEV ? "http://localhost:8000" : "");

export const api = axios.create({
  baseURL,
  // Render's free tier can take a while to wake up after being idle.
  timeout: 70000,
  // The Day 2 refresh token is an HttpOnly cookie. The backend only allows exact origins,
  // so this does not expose the app to arbitrary cross-site credentialed requests.
  withCredentials: true,
});

// ---- Cold start handling (Phase 5) ----
// Render's free plan sleeps when idle. Before the first real request (and after a long quiet
// period) we ping /health until the server answers, and the page shows a "waking up" banner
// meanwhile (see services/wake.js and components/WakingBanner.jsx).
// "Probably still starting" = no answer at all (network error / timeout) or a bare 502/503/504
// from the host's proxy. An answer that carries our own JSON error code means the server IS up.
function isWakingError(err) {
  if (!err?.response) {
    // No answer. Only a real network problem or timeout counts. A plain Error thrown by our own
    // code (for example "backend address is not set") is a setup mistake: report it at once.
    return Boolean(err?.request) || err?.code === "ECONNABORTED" || err?.code === "ERR_NETWORK";
  }
  const { status, data } = err.response;
  return [502, 503, 504].includes(status) && !data?.error?.code;
}

export const wake = createWakeController({
  ping: async () => {
    // skipWake: this IS the wake-up call, so it must not wait for itself.
    const { data } = await api.get("/health", { timeout: 15000, skipWake: true });
    return data;
  },
  isWakingError,
  // On your own computer a stopped backend should be reported quickly, not after a minute.
  maxWaitMs: import.meta.env.DEV ? 10000 : 100000,
});

// Every request carries the session ID.
api.interceptors.request.use(async (config) => {
  if (!baseURL) {
    // Without a backend address the request would go to the frontend's own host.
    return Promise.reject(
      new Error("The backend address is not set. Set VITE_API_BASE_URL on the frontend host and redeploy.")
    );
  }
  config.headers["X-Session-ID"] = getSessionId();
  const accessToken = getAccessToken();
  if (accessToken) config.headers["Authorization"] = `Bearer ${accessToken}`;
  if (!config.skipWake) await wake.ensureAwake(); // resolves at once when the server was seen recently
  return config;
});

// Any answer from the server (even an error answer) proves it is awake.
api.interceptors.response.use(
  (response) => {
    wake.markAlive();
    return response;
  },
  (error) => {
    if (error?.response && !isWakingError(error)) wake.markAlive();
    // No answer to a real request (not the wake-up ping itself): do not trust the last "alive".
    else if (isWakingError(error) && !error?.config?.skipWake) wake.markStale();
    return Promise.reject(error);
  }
);

export const API_BASE_URL = baseURL;

export async function getHealth() {
  // force: the "Check again" button must really ask the server, not trust the last answer.
  // This retries while the server wakes up and returns the /health data.
  return wake.ensureAwake({ force: true });
}

// ---- Documents (Phase 2) ----
// Uploads can take longer than normal calls, so they get their own, longer timeout.
export async function uploadDocuments(files, onProgress) {
  const form = new FormData();
  files.forEach((f) => form.append("files", f)); // field name must match the backend ("files")
  // No Content-Type header here: the browser adds it, including the multipart boundary.
  const { data } = await api.post("/documents/upload", form, {
    timeout: 300000,
    onUploadProgress: (e) => {
      if (onProgress && e.total) onProgress(Math.round((e.loaded * 100) / e.total));
    },
  });
  return data.documents;
}

export async function listDocuments() {
  const { data } = await api.get("/documents");
  return data.documents;
}

export async function getDocumentStatus(id) {
  const { data } = await api.get(`/documents/${encodeURIComponent(id)}/status`);
  return data;
}

export async function deleteDocument(id) {
  const { data } = await api.delete(`/documents/${encodeURIComponent(id)}`);
  return data;
}

// ---- Chat (Phase 3) ----
// Uses the same Axios instance, so X-Session-ID is added automatically.
// Gemini can take a while (the backend waits up to ~40 s, plus one retry), so this call gets a
// longer timeout than the default, like uploads do.
export async function sendChatQuestion(question) {
  const { data } = await api.post("/chat", { question }, { timeout: 100000 });
  return data; // { answer: string, sources: [{ document_id, document_name, page, snippet }] }
}

// Turns any Axios error into a short, human-readable message.
export function errorMessage(err) {
  const apiMsg = err?.response?.data?.error?.message;
  if (apiMsg) return apiMsg;
  if (err?.code === "ECONNABORTED") return "The server took too long to respond. It may be waking up; wait a few seconds and try again.";
  if (err?.request && !err?.response) return "Cannot reach the backend. It may be waking up (free hosting can take about a minute), or its ALLOWED_ORIGINS setting may not include this website.";
  return err?.message || "Something went wrong.";
}
