// Run with: npm test (Node's built-in test runner; no browser needed)
import assert from "node:assert/strict";
import { existsSync, readFileSync } from "node:fs";
import { test } from "node:test";
import * as vercelModule from "../vercel.config.mjs";
import { buildConfig } from "../vercel.config.mjs";

function apiRewrite(config) {
  return config.rewrites.find((rule) => rule.source === "/api/(.*)");
}

function headerMap(config) {
  const rule = config.headers.find((item) => item.source === "/(.*)");
  return Object.fromEntries(rule.headers.map(({ key, value }) => [key, value]));
}

test("exports the NAMED config object documented by Vercel (not a default export)", () => {
  // https://vercel.com/docs/project-configuration/vercel-ts
  // "the final set of rules and configuration properties must be in a `config` struct export"
  assert.equal(typeof vercelModule.config, "object");
  assert.ok(Array.isArray(vercelModule.config.rewrites));
  assert.equal(vercelModule.default, undefined);
});

test("a full Render URL becomes the /api rewrite destination", () => {
  const config = buildConfig({ RENDER_BACKEND_URL: "https://documind-api-abc1.onrender.com" });
  assert.deepEqual(apiRewrite(config), {
    source: "/api/(.*)",
    destination: "https://documind-api-abc1.onrender.com/$1",
  });
});

test("a host-only value gets https:// and a trailing slash is removed", () => {
  const config = buildConfig({ RENDER_BACKEND_URL: "documind-api-abc1.onrender.com/" });
  assert.equal(apiRewrite(config).destination, "https://documind-api-abc1.onrender.com/$1");
});

test("the SPA fallback stays last", () => {
  const config = buildConfig({ RENDER_BACKEND_URL: "https://documind-api-abc1.onrender.com" });
  assert.equal(config.rewrites.at(-1).source, "/(.*)");
  assert.equal(config.rewrites.at(-1).destination, "/index.html");
});

test("a local build without the variable keeps only the SPA fallback", () => {
  const config = buildConfig({});
  assert.equal(apiRewrite(config), undefined);
  assert.deepEqual(config.rewrites, [{ source: "/(.*)", destination: "/index.html" }]);
});

test("a Vercel build without the variable fails instead of deploying a placeholder", () => {
  assert.throws(
    () => buildConfig({ VERCEL: "1" }),
    /RENDER_BACKEND_URL is required on Vercel/
  );
});

test("non-HTTPS, credentialed, placeholder, and path values are rejected", () => {
  assert.throws(
    () => buildConfig({ RENDER_BACKEND_URL: "http://documind-api-abc1.onrender.com" }),
    /must use https/
  );
  assert.throws(
    () => buildConfig({ RENDER_BACKEND_URL: "https://user:pass@documind-api-abc1.onrender.com" }),
    /must not contain credentials/
  );
  assert.throws(
    () => buildConfig({ RENDER_BACKEND_URL: "https://REPLACE_WITH_RENDER_BACKEND.onrender.com" }),
    /placeholder/
  );
  assert.throws(
    () => buildConfig({ RENDER_BACKEND_URL: "https://documind-api-abc1.onrender.com/api" }),
    /origin only/
  );
});

// ------------------------------------------------------------------ security headers
test("security headers are emitted for local and Vercel builds", () => {
  for (const env of [
    {},
    { RENDER_BACKEND_URL: "https://documind-api-abc1.onrender.com" },
  ]) {
    const headers = headerMap(buildConfig(env));
    assert.equal(headers["X-Content-Type-Options"], "nosniff");
    assert.equal(headers["X-Frame-Options"], "DENY");
    assert.equal(headers["Referrer-Policy"], "strict-origin-when-cross-origin");
    assert.match(headers["Permissions-Policy"], /camera=\(\)/);
    assert.match(headers["Content-Security-Policy"], /default-src 'self'/);
  }
});

test("the CSP keeps the frontend same-origin and escapes framing", () => {
  const csp = headerMap(buildConfig({}))["Content-Security-Policy"];
  assert.match(csp, /script-src 'self'/);
  assert.match(csp, /style-src 'self' 'unsafe-inline'/);
  assert.match(csp, /connect-src 'self'/);
  assert.match(csp, /frame-ancestors 'none'/);
  assert.match(csp, /object-src 'none'/);
  assert.doesNotMatch(csp, /unsafe-eval/);
  assert.doesNotMatch(csp, /https?:\/\//);
});

test("HSTS is production-only and omits includeSubDomains", () => {
  const preview = headerMap(buildConfig({ VERCEL_ENV: "preview" }));
  assert.equal(preview["Strict-Transport-Security"], undefined);

  const production = headerMap(buildConfig({ VERCEL_ENV: "production" }));
  assert.equal(
    production["Strict-Transport-Security"],
    "max-age=31536000"
  );
  assert.doesNotMatch(production["Strict-Transport-Security"], /includeSubDomains/i);
});

test("install, build and output commands are pinned in the config file", () => {
  const config = buildConfig({ RENDER_BACKEND_URL: "https://documind-api-abc1.onrender.com" });
  assert.equal(config.installCommand, "npm ci");
  assert.equal(config.buildCommand, "npm run build");
  assert.equal(config.outputDirectory, "dist");
});

test("headers do not disturb the rewrite order", () => {
  const config = buildConfig({ RENDER_BACKEND_URL: "https://documind-api-abc1.onrender.com" });
  assert.equal(config.rewrites[0].source, "/api/(.*)");
  assert.equal(config.rewrites.at(-1).destination, "/index.html");
});

test("vercel.ts is the single config entry delegating to vercel.config.mjs", () => {
  const entry = readFileSync(new URL("../vercel.ts", import.meta.url), "utf8");
  assert.match(entry, /from "\.\/vercel\.config\.mjs"/);
  assert.match(entry, /export const config = buildConfig\(\)/);
  assert.equal(existsSync(new URL("../vercel.json", import.meta.url)), false);
  assert.equal(existsSync(new URL("../vercel.mjs", import.meta.url)), false);
});

test("package.json pins the Vite build script and supported Node range", () => {
  const pkg = JSON.parse(readFileSync(new URL("../package.json", import.meta.url), "utf8"));
  assert.equal(pkg.scripts.build, "vite build");
  assert.match(pkg.engines.node, /20\.19\.0/);
  assert.match(pkg.engines.node, /22\.12\.0/);
  assert.equal(existsSync(new URL("../package-lock.json", import.meta.url)), true);
});
