// Build-time guards for the frontend.
//
// `VITE_API_BASE_URL` is baked into the JavaScript bundle while Vite builds. A missing or
// wrong value can only be noticed by the first visitor, so a Vercel build now fails early
// instead of deploying an app that cannot reach the API. A local `npm run build` is not a
// Vercel build (VERCEL is unset), so it keeps working with the development fallback.
//
// The production value is always `/api`: browser requests stay same-origin and Vercel's
// `vercel.json` rewrite forwards them to Render. That same-origin prefix is what keeps the
// HttpOnly refresh cookie first-party; a full Render URL here would break authentication CORS.

const SAME_ORIGIN_PATH = /^\/[A-Za-z0-9._~!$&'()*+,;=:@%/-]*$/;

export function normalizeApiBaseUrl(raw) {
  const value = String(raw || "").trim();
  if (!value) return "";

  if (value.startsWith("/")) {
    if (!SAME_ORIGIN_PATH.test(value) || value.startsWith("//")) {
      throw new Error("VITE_API_BASE_URL is not a valid same-origin path.");
    }
    // `/api/` and `/api` mean the same endpoint; keep exactly one canonical form.
    const trimmed = value.replace(/\/+$/, "");
    return trimmed || "/";
  }

  let url;
  try {
    url = new URL(value);
  } catch {
    throw new Error("VITE_API_BASE_URL is not a valid URL.");
  }
  if (url.protocol !== "http:" && url.protocol !== "https:") {
    throw new Error("VITE_API_BASE_URL must use http:// or https://.");
  }
  if (url.username || url.password) {
    throw new Error("VITE_API_BASE_URL must not contain credentials.");
  }
  if (url.search || url.hash) {
    throw new Error("VITE_API_BASE_URL must not contain a query string or fragment.");
  }
  const path = url.pathname.replace(/\/+$/, "");
  return `${url.origin}${path}`;
}

export function assertVercelApiBaseUrl(env = process.env) {
  if (!env.VERCEL) return "";

  const value = normalizeApiBaseUrl(env.VITE_API_BASE_URL);
  if (!value) {
    throw new Error(
      "VITE_API_BASE_URL is required on Vercel. Set it to /api, then redeploy."
    );
  }
  if (value !== "/api") {
    throw new Error(
      `VITE_API_BASE_URL must be exactly /api on Vercel (got ${value}). ` +
        "The same-origin /api rewrite and the HttpOnly refresh cookie depend on it."
    );
  }
  return value;
}
