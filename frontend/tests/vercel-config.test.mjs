// Run with: npm test (Node's built-in test runner; no browser needed)
import assert from "node:assert/strict";
import { test } from "node:test";
import { buildConfig } from "../vercel.mjs";

function apiRewrite(config) {
  return config.rewrites.find((rule) => rule.source === "/api/(.*)");
}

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
