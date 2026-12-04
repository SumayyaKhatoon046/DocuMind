// Vercel build-time configuration for the DocuMind frontend.
//
// Vercel reads this file when the project Root Directory is `frontend`.
// `RENDER_BACKEND_URL` is a Vercel Environment Variable (Production, and Preview
// if you use preview deployments). It is NOT a VITE_ variable, so it is used only
// while generating the rewrite and is never shipped to the browser.
//
// The rewrite keeps browser calls same-origin under /api, which is required for the
// HttpOnly refresh cookie. The backend must use REFRESH_COOKIE_PATH=/api/auth.
//
// If the variable is missing on Vercel, fail the build instead of deploying a
// placeholder destination. A local `npm run build` (VERCEL unset) still succeeds
// without a backend URL.
function normalizeBackendUrl(raw) {
  const value = String(raw || "").trim();
  if (!value) return "";

  const withScheme = /^https?:\/\//i.test(value) ? value : `https://${value}`;
  let url;
  try {
    url = new URL(withScheme);
  } catch {
    throw new Error("RENDER_BACKEND_URL is not a valid URL.");
  }

  if (url.protocol !== "https:") {
    throw new Error("RENDER_BACKEND_URL must use https://.");
  }
  if (url.username || url.password) {
    throw new Error("RENDER_BACKEND_URL must not contain credentials.");
  }
  if (url.pathname !== "/" || url.search || url.hash) {
    throw new Error("RENDER_BACKEND_URL must be an origin only (no path, query, or fragment).");
  }
  if (url.hostname.toLowerCase().includes("replace_")) {
    throw new Error("RENDER_BACKEND_URL still contains a placeholder.");
  }

  // URL.origin removes a trailing slash and normalizes the host.
  return url.origin;
}

export function buildConfig(env = process.env) {
  const backend = normalizeBackendUrl(env.RENDER_BACKEND_URL);

  if (!backend && env.VERCEL) {
    throw new Error(
      "RENDER_BACKEND_URL is required on Vercel. Set it to the deployed Render HTTPS origin, then redeploy."
    );
  }

  return {
    rewrites: [
      ...(backend
        ? [{ source: "/api/(.*)", destination: `${backend}/$1` }]
        : []),
      // Keep the SPA fallback last so client-side routes still load.
      { source: "/(.*)", destination: "/index.html" },
    ],
  };
}

export const config = buildConfig();
