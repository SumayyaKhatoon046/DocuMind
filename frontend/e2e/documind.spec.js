// End-to-end smoke test: real browser -> real Vite dev server -> real backend -> fake Gemini.
// The fake Gemini server is local; the backend also gets a dead external proxy so a bad SDK
// configuration fails fast instead of calling the real Gemini API.
import { expect, test } from "@playwright/test";
import { spawn } from "node:child_process";
import { once } from "node:events";
import fs from "node:fs";
import http from "node:http";
import net from "node:net";
import os from "node:os";
import path from "node:path";
import { setTimeout as sleep } from "node:timers/promises";
import { fileURLToPath } from "node:url";

const frontendDir = fileURLToPath(new URL("..", import.meta.url));
const rootDir = path.resolve(frontendDir, "..");
const backendDir = path.join(rootDir, "backend");
const qaDir = path.join(rootDir, "qa_logs");
const sessionId = "123e4567-e89b-42d3-8456-426614174000";
// Tiny valid one-page PDF containing the words the fake Gemini answer quotes.
const PDF_BASE64 =
  "JVBERi0xLjQKMSAwIG9iago8PCAvVHlwZSAvQ2F0YWxvZyAvUGFnZXMgMiAwIFIgPj4KZW5kb2JqCjIgMCBvYmoKPDwgL1R5cGUgL1BhZ2VzIC9LaWRzIFs0IDAgUl0gL0NvdW50IDEgPj4KZW5kb2JqCjMgMCBvYmoKPDwgL1R5cGUgL0ZvbnQgL1N1YnR5cGUgL1R5cGUxIC9CYXNlRm9udCAvSGVsdmV0aWNhID4+CmVuZG9iago0IDAgb2JqCjw8IC9UeXBlIC9QYWdlIC9QYXJlbnQgMiAwIFIgL01lZGlhQm94IFswIDAgNjEyIDc5Ml0gL0NvbnRlbnRzIDUgMCBSIC9SZXNvdXJjZXMgPDwgL0ZvbnQgPDwgL0YxIDMgMCBSID4+ID4+ID4+CmVuZG9iago1IDAgb2JqCjw8IC9MZW5ndGggMzA2ID4+CnN0cmVhbQpCVCAvRjEgMTAgVGYgNDAgNzUwIFRkIDEyIFRMCihSZXRyaWV2YWwgYXVnbWVudGVkIGdlbmVyYXRpb24gY29tYmluZXMgYSBzZWFyY2ggc3RlcCB3aXRoIGEgbGFuZ3VhZ2UgbW9kZWwuIEZpcnN0IHRoZSkgVGogVCoKKHN5c3RlbSBmaW5kcyBwYXNzYWdlcyB0aGF0IG1hdGNoIHRoZSBxdWVzdGlvbi4gVGhlbiB0aGUgbW9kZWwgd3JpdGVzIGFuIGFuc3dlciB0aGF0IGlzKSBUaiBUKgooZ3JvdW5kZWQgaW4gdGhvc2UgcGFzc2FnZXMuIFRoaXMga2VlcHMgYW5zd2VycyB0aWVkIHRvIHRoZSBzb3VyY2UgZG9jdW1lbnRzLikgVGogVCoKRVQKZW5kc3RyZWFtCmVuZG9iagp4cmVmCjAgNgowMDAwMDAwMDAwIDY1NTM1IGYgCjAwMDAwMDAwMDkgMDAwMDAgbiAKMDAwMDAwMDA1OCAwMDAwMCBuIAowMDAwMDAwMTE1IDAwMDAwIG4gCjAwMDAwMDAxODUgMDAwMDAgbiAKMDAwMDAwMDMxMSAwMDAwMCBuIAp0cmFpbGVyCjw8IC9TaXplIDYgL1Jvb3QgMSAwIFIgPj4Kc3RhcnR4cmVmCjY2OAolJUVPRgo=";

let fakeGemini;
let fakeUrl;
let backendProcess;
let viteProcess;
let backendLog;
let viteLog;
let storageDir;
let backendUrl;
let viteUrl;
let proxyServer;
let proxyUrl;
const fakeRequests = [];

function freePort() {
  return new Promise((resolve, reject) => {
    const server = net.createServer();
    server.once("error", reject);
    server.listen(0, "127.0.0.1", () => {
      const { port } = server.address();
      server.close(() => resolve(port));
    });
  });
}

async function waitFor(url, label, timeoutMs = 60_000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    try {
      const r = await fetch(url);
      if (r.ok) return;
    } catch {
      // server not listening yet
    }
    await sleep(200);
  }
  throw new Error(`${label} did not become ready within ${timeoutMs}ms`);
}

async function stop(child) {
  if (!child || child.exitCode !== null) return;
  child.kill("SIGTERM");
  await Promise.race([once(child, "exit"), sleep(3000)]);
  if (child.exitCode === null) {
    child.kill("SIGKILL");
    await Promise.race([once(child, "exit"), sleep(3000)]);
  }
}

test.beforeAll(async () => {
  fs.mkdirSync(qaDir, { recursive: true });
  storageDir = fs.mkdtempSync(path.join(os.tmpdir(), "documind-e2e-"));

  fakeGemini = http.createServer((req, res) => {
    const chunks = [];
    req.on("data", (c) => chunks.push(c));
    req.on("end", () => {
      const body = JSON.parse(Buffer.concat(chunks).toString() || "{}");
      fakeRequests.push({ path: req.url, body });
      res.setHeader("content-type", "application/json");
      if (req.url.includes("mbed")) {
        const n = body.requests?.length ?? 1;
        res.end(JSON.stringify({ embeddings: Array.from({ length: n }, () => ({ values: [0.1, 0.2, 0.3, 0.4] })) }));
        return;
      }
      res.end(
        JSON.stringify({
          candidates: [
            {
              content: {
                role: "model",
                parts: [
                  { text: "private thoughts", thought: true },
                  { text: "Employees get 25 days." },
                ],
              },
              finishReason: "STOP",
            },
          ],
        })
      );
    });
  });
  await new Promise((resolve) => fakeGemini.listen(0, "127.0.0.1", resolve));
  fakeUrl = `http://127.0.0.1:${fakeGemini.address().port}`;

  const backendPort = await freePort();
  const vitePort = await freePort();
  backendUrl = `http://127.0.0.1:${backendPort}`;
  viteUrl = `http://127.0.0.1:${vitePort}`;

  // A tiny same-origin proxy that mimics the Vercel rewrite: /api/* goes to the backend
  // with the prefix stripped, everything else goes to the Vite dev server. This lets the
  // browser exercise the real /api cookie path instead of calling the backend directly.
  proxyServer = http.createServer((req, res) => {
    const isApi = req.url === "/api" || req.url.startsWith("/api/");
    const base = isApi ? backendUrl : viteUrl;
    const pathAndQuery = isApi ? req.url.slice(4) || "/" : req.url;
    const target = new URL(pathAndQuery, base);
    const upstream = http.request(
      {
        protocol: target.protocol,
        hostname: target.hostname,
        port: target.port,
        path: `${target.pathname}${target.search}`,
        method: req.method,
        headers: { ...req.headers, host: target.host },
      },
      (upstreamRes) => {
        res.writeHead(upstreamRes.statusCode || 502, upstreamRes.headers);
        upstreamRes.pipe(res);
      }
    );
    upstream.on("error", () => {
      if (!res.headersSent) res.writeHead(502, { "content-type": "text/plain; charset=utf-8" });
      res.end("Local proxy could not reach the target.");
    });
    req.pipe(upstream);
  });
  await new Promise((resolve, reject) => {
    proxyServer.once("error", reject);
    proxyServer.listen(0, "127.0.0.1", resolve);
  });
  proxyUrl = `http://127.0.0.1:${proxyServer.address().port}`;

  const backendEnv = {
    ...process.env,
    // Hermetic test environment: never inherit real credentials from backend/.env.
    // Empty DB values make the app use its in-memory repositories, so no real Neon row is
    // written. The console email sender never leaves the process, so no real email is sent.
    DATABASE_URL: "",
    DATABASE_URL_DIRECT: "",
    EMAIL_PROVIDER: "console",
    DEV_PRINT_EMAIL_TOKENS: "false",
    RESEND_API_KEY: "",
    SMTP_HOST: "",
    EMAIL_FROM: "",
    STORAGE_BACKEND: "local",
    STORAGE_DIR: storageDir,
    ALLOWED_ORIGINS: proxyUrl,
    // Match the production /api prefix so the refresh cookie path is exercised end to end.
    REFRESH_COOKIE_PATH: "/api/auth",
    APP_ENV: "development",
    INDEX_SIGNING_KEY: "k".repeat(48),
    JWT_SECRET: "j".repeat(64),
    GOOGLE_API_KEY: "dummy" + "-key-not-real", // constructed so secret scanners see no fixed key
    GOOGLE_GEMINI_BASE_URL: fakeUrl,
    EMBEDDING_DIMENSIONS: "4",
    GEMINI_TEXT_MODEL: "text-model-x",
    GENERATION_TIMEOUT_SECONDS: "10",
    QUERY_EMBEDDING_TIMEOUT_SECONDS: "10",
    QUERY_EMBEDDING_MAX_RETRIES: "0",
    HTTP_PROXY: "http://127.0.0.1:9",
    HTTPS_PROXY: "http://127.0.0.1:9",
    http_proxy: "http://127.0.0.1:9",
    https_proxy: "http://127.0.0.1:9",
    NO_PROXY: "127.0.0.1,localhost",
    no_proxy: "127.0.0.1,localhost",
  };
  backendLog = fs.openSync(path.join(qaDir, "playwright_backend.log"), "w");
  const python = path.join(backendDir, ".venv", "Scripts", "python.exe");
  backendProcess = spawn(
    python,
    ["-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", String(backendPort), "--workers", "1"],
    { cwd: backendDir, env: backendEnv, stdio: ["ignore", backendLog, backendLog] }
  );
  await waitFor(`${backendUrl}/health`, "backend");

  viteLog = fs.openSync(path.join(qaDir, "playwright_vite.log"), "w");
  viteProcess = spawn(
    process.execPath,
    [path.join(frontendDir, "node_modules", "vite", "bin", "vite.js"), "--host", "127.0.0.1", "--port", String(vitePort), "--strictPort"],
    {
      cwd: frontendDir,
      // Same-origin mode: the browser calls /api/* and the local proxy forwards it.
      env: { ...process.env, VITE_API_BASE_URL: "/api" },
      stdio: ["ignore", viteLog, viteLog],
    }
  );
  await waitFor(viteUrl, "frontend");
  await waitFor(proxyUrl, "proxy");
});

test.afterAll(async () => {
  await stop(viteProcess);
  await stop(backendProcess);
  if (proxyServer) await new Promise((resolve) => proxyServer.close(resolve));
  if (backendLog !== undefined) fs.closeSync(backendLog);
  if (viteLog !== undefined) fs.closeSync(viteLog);
  await new Promise((resolve) => fakeGemini?.close(resolve));
  if (storageDir) fs.rmSync(storageDir, { recursive: true, force: true });
});

test("public home, signup/login, then uploads a PDF and asks a grounded question in a real browser", async ({ page }) => {
  const pageErrors = [];
  page.on("pageerror", (err) => pageErrors.push(err?.stack || String(err)));
  await page.addInitScript((id) => localStorage.setItem("documind_session_id", id), sessionId);

  // 1. The root route is the public Home Page; chat is protected.
  await page.goto(proxyUrl);
  await expect(page.getByRole("heading", { name: /Ask your documents/ })).toBeVisible();
  await expect(page.getByRole("link", { name: "Sign up" }).first()).toBeVisible();

  // 2. Create and verify an account. In development the signup response includes the token
  //    (no real email provider is configured for this local test).
  const email = `e2e.${Date.now()}@example.com`;
  const password = "CorrectHorseBatteryStaple42";
  await page.goto(`${proxyUrl}/signup`);
  await page.fill("#signup-email", email);
  await page.fill("#signup-password", password);
  await page.fill("#signup-password-confirm", password);
  const [signupResponse] = await Promise.all([
    page.waitForResponse((r) => r.url().includes("/auth/signup") && r.request().method() === "POST"),
    page.getByRole("button", { name: "Create account" }).click(),
  ]);
  expect(signupResponse.status()).toBe(201);
  const { verification_token: verificationToken } = await signupResponse.json();
  expect(verificationToken).toBeTruthy();

  await page.goto(`${proxyUrl}/verify-email?token=${encodeURIComponent(verificationToken)}`);
  await expect(page.getByText("Email verified", { exact: false })).toBeVisible();

  // 3. Explicit login. Clear the signup session cookie first so the login form is shown
  //    deterministically (the verified signup session may otherwise auto-authenticate).
  await page.context().clearCookies();
  await page.goto(`${proxyUrl}/login`);
  await page.fill("#login-email", email);
  await page.fill("#login-password", password);
  await page.getByRole("button", { name: "Sign in" }).click();
  await page.waitForURL(/\/chat/);
  await expect(page.getByRole("heading", { name: "DocuMind", exact: true })).toBeVisible();
  await expect(page.getByText("Backend", { exact: false }).first()).toBeVisible();

  // 3b. Reload: the access token is memory-only, so the app must refresh through the
  // same /api/auth path. This is the regression guard for the refresh-cookie path.
  await page.reload();
  await expect(page.getByRole("heading", { name: "DocuMind", exact: true })).toBeVisible();
  expect(page.url()).toContain("/chat");

  // 4. Upload, ask, cite and delete (the original chat coverage).
  await page.locator('input[type="file"]').setInputFiles({
    name: "policy.pdf",
    mimeType: "application/pdf",
    buffer: Buffer.from(PDF_BASE64, "base64"),
  });
  await expect(page.getByText("policy.pdf")).toBeVisible();
  await expect(page.getByText("Ready", { exact: true })).toBeVisible();

  const input = page.locator("#chat-input");
  await expect(input).toBeEnabled();
  await input.fill("How much leave?");
  await page.getByRole("button", { name: "Send" }).click();

  const log = page.getByRole("log", { name: "Conversation" });
  await expect(log).toContainText("Employees get 25 days.");
  await expect(log).toContainText("policy.pdf");
  expect(await log.innerText()).not.toContain("private thoughts");

  expect(fakeRequests.some((r) => r.path.includes("mbed"))).toBe(true);
  expect(fakeRequests.some((r) => r.path.includes("generateContent"))).toBe(true);

  const docsSection = page.locator("section[aria-labelledby='docs-title']");
  await expect(docsSection.getByText("policy.pdf")).toBeVisible();
  await docsSection.getByRole("button", { name: "Delete policy.pdf" }).click();
  await docsSection.getByRole("button", { name: "Yes, delete" }).click();
  await expect(docsSection.getByText("No documents yet. Upload one to get started.")).toBeVisible();

  // Regression guard for the login/signup Rules-of-Hooks violation: a successful login must
  // not raise an uncaught React render error.
  expect(pageErrors, pageErrors.join("\n")).toEqual([]);
});
