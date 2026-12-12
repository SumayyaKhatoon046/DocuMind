// Vercel build-time configuration logic for the DocuMind frontend.
//
// This is a plain logic module, NOT a Vercel configuration filename: Vercel
// loads the project configuration from `vercel.ts` (project Root Directory
// `frontend`), which imports and re-exports the config built here.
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

  // The app loads only same-origin scripts/styles; inline style attributes are used by
  // React components, hence style-src 'unsafe-inline'. API calls are same-origin via the
  // /api rewrite, so connect-src 'self' is sufficient (no backend origin is exposed).
  const contentSecurityPolicy = [
    "default-src 'self'",
    "script-src 'self'",
    "style-src 'self' 'unsafe-inline'",
    "img-src 'self' data: blob:",
    "font-src 'self' data:",
    "connect-src 'self'",
    "object-src 'none'",
    "base-uri 'self'",
    "form-action 'self'",
    "frame-ancestors 'none'",
    "upgrade-insecure-requests",
  ].join("; ");

  const headers = [
    { key: "Content-Security-Policy", value: contentSecurityPolicy },
    { key: "X-Content-Type-Options", value: "nosniff" },
    { key: "X-Frame-Options", value: "DENY" },
    { key: "Referrer-Policy", value: "strict-origin-when-cross-origin" },
    { key: "Permissions-Policy", value: "camera=(), microphone=(), geolocation=()" },
  ];

  // HSTS is only meaningful over HTTPS and is limited to the production deployment.
  // includeSubDomains is intentionally omitted: not every related subdomain is verified
  // to support HTTPS, and adding it could take siblings offline.
  if (env.VERCEL_ENV === "production") {
    headers.push({
      key: "Strict-Transport-Security",
      value: "max-age=31536000",
    });
  }

  return {
    // Pinned here (single source of truth) so a dashboard override cannot silently
    // diverge from the repository: reproducible install from the lockfile, the
    // package.json build script, and Vite's conventional output directory.
    installCommand: "npm ci",
    buildCommand: "npm run build",
    outputDirectory: "dist",
    headers: [{ source: "/(.*)", headers }],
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
