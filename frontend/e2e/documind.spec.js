// End-to-end smoke test: real browser -> real Vite dev server -> real backend -> fake Gemini.
// The fake Gemini server is local; the backend also gets a dead external proxy so a bad SDK
// configuration fails fast instead of calling the real Gemini API.
import { expect, test } from "@playwright/test";
import { spawn } from "node:child_process";
import crypto from "node:crypto";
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
  // No pid means the spawn never produced a process: there is nothing to wait for.
  if (!child || child.exitCode !== null || child.pid === undefined) return;
  child.kill("SIGTERM");
  await Promise.race([once(child, "exit"), sleep(3000)]);
  if (child.exitCode === null) {
    child.kill("SIGKILL");
    await Promise.race([once(child, "exit"), sleep(3000)]);
  }
}

// Spawn failures and early exits are otherwise silent (the log file stays empty).
function wireChildDiagnostics(child, label, logFd) {
  if (!child) return;
  const write = (text) => {
    if (logFd === undefined) return;
    try {
      fs.writeSync(logFd, `[${label}] ${text}\n`);
    } catch {
      // the log may already be closed during teardown
    }
  };
  child.on("error", (error) => write(`spawn error: ${error?.message || error}`));
  child.on("exit", (code, signal) => write(`exit code=${code} signal=${signal}`));
}

function logTail(file, lines = 15) {
  try {
    return fs.readFileSync(file, "utf8").trim().split("\n").slice(-lines).join("\n");
  } catch {
    return "";
  }
}

let accountSequence = 0;
function uniqueEmail(label) {
  accountSequence += 1;
  return `e2e.${label}.${Date.now()}.${accountSequence}@example.com`;
}

// Test-only backend route from tests/e2e_server.py. It returns the token the console
// sender was handed, so the spec never reads a token from a public HTTP response or log.
async function capturedEmailToken(kind, email) {
  const url =
    `${backendUrl}/__e2e__/email-token` +
    `?kind=${encodeURIComponent(kind)}&email=${encodeURIComponent(email)}`;
  const deadline = Date.now() + 10_000;
  while (Date.now() < deadline) {
    const response = await fetch(url);
    if (response.ok) return (await response.json()).token;
    await sleep(200);
  }
  throw new Error(`no ${kind} token was captured for the test account`);
}

async function signupAndVerify(page, email, password, { legacyQueryToken = false } = {}) {
  await page.goto(`${proxyUrl}/signup`);
  await page.fill("#signup-email", email);
  await page.fill("#signup-password", password);
  await page.fill("#signup-password-confirm", password);
  const [signupResponse] = await Promise.all([
    page.waitForResponse(
      (r) => r.url().includes("/auth/signup") && r.request().method() === "POST"
    ),
    page.getByRole("button", { name: "Create account" }).click(),
  ]);
  expect(signupResponse.status()).toBe(201);

  // Production signup is deliberately neutral: no session and no verification token.
  const body = await signupResponse.json();
  expect(body).toEqual({
    message:
      "If this email can be registered, a verification link will be sent. " +
      "Verify your email before signing in.",
    verification_required: true,
  });
  expect(body).not.toHaveProperty("verification_token");
  expect(body).not.toHaveProperty("access_token");
  expect(body).not.toHaveProperty("session_id");

  // Let the SPA finish its post-signup navigation first; otherwise it can replace the
  // fragment link below with a state-only /verify-email route and lose the token.
  await page.waitForURL(/\/verify-email/);
  const token = await capturedEmailToken("verification", email);
  const link = legacyQueryToken
    ? `${proxyUrl}/verify-email?token=${encodeURIComponent(token)}`
    : `${proxyUrl}/verify-email#token=${encodeURIComponent(token)}`;
  // Fragment-only navigation from the state-based /verify-email route is
  // same-document: useUrlToken picks the token up from the new location and strips
  // it from the address bar. Do NOT reload here -- after stripping, a reload would
  // remount the page with no token and report the (valid) link as invalid. That
  // goto+reload race was the flaky failure this helper used to hit.
  await page.goto(link);
  await expect(page.getByText("Email verified", { exact: false })).toBeVisible();
}

async function loginThroughUi(page, email, password) {
  await page.goto(`${proxyUrl}/login`);
  await page.fill("#login-email", email);
  await page.fill("#login-password", password);
  const [response] = await Promise.all([
    page.waitForResponse(
      (r) => r.url().includes("/auth/login") && r.request().method() === "POST"
    ),
    page.getByRole("button", { name: "Sign in" }).click(),
  ]);
  return response;
}

// Idempotent: safe from afterAll and from a failed beforeAll.
async function teardownStack() {
  await stop(viteProcess);
  viteProcess = undefined;
  await stop(backendProcess);
  backendProcess = undefined;

  if (proxyServer) {
    const server = proxyServer;
    proxyServer = undefined;
    if (server.listening) await new Promise((resolve) => server.close(resolve));
  }
  if (backendLog !== undefined) {
    try {
      fs.closeSync(backendLog);
    } catch {
      // already closed
    }
    backendLog = undefined;
  }
  if (viteLog !== undefined) {
    try {
      fs.closeSync(viteLog);
    } catch {
      // already closed
    }
    viteLog = undefined;
  }
  if (fakeGemini) {
    const server = fakeGemini;
    fakeGemini = undefined;
    await new Promise((resolve) => server.close(resolve));
  }
  if (storageDir) {
    fs.rmSync(storageDir, { recursive: true, force: true });
    storageDir = undefined;
  }
}

test.beforeAll(async () => {
  try {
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
      // A question containing this marker makes the model reply with the exact
      // "not found" sentence, so the UI fallback state can be captured deterministically.
      const fallback = JSON.stringify(body).includes("force-fallback");
      res.end(
        JSON.stringify({
          candidates: [
            {
              content: {
                role: "model",
                parts: [
                  { text: "private thoughts", thought: true },
                  {
                    text: fallback
                      ? "I couldn't find this information in your uploaded documents."
                      : "Employees get 25 days.",
                  },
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
  // Resolve the backend interpreter portably: explicit override (CI), then the
  // conventional venv layout for the host OS, then a PATH lookup via the shell-free
  // spawn fallback ("python3" on Unix, "python" elsewhere). The Windows path is the
  // historical local-dev default and is tried first on win32 only.
  const venvPython =
    process.platform === "win32"
      ? path.join(backendDir, ".venv", "Scripts", "python.exe")
      : path.join(backendDir, ".venv", "bin", "python");
  const python =
    process.env.DOCUMIND_E2E_PYTHON ||
    (fs.existsSync(venvPython) ? venvPython : process.platform === "win32" ? "python" : "python3");
  // tests.e2e_server disables the dotenv source and rejects any open of backend/.env.
  backendProcess = spawn(
    python,
    ["-m", "uvicorn", "tests.e2e_server:app", "--host", "127.0.0.1", "--port", String(backendPort), "--workers", "1"],
    { cwd: backendDir, env: backendEnv, stdio: ["ignore", backendLog, backendLog] }
  );
  wireChildDiagnostics(backendProcess, "backend", backendLog);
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
  wireChildDiagnostics(viteProcess, "vite", viteLog);
  await waitFor(viteUrl, "frontend");
  await waitFor(proxyUrl, "proxy");
  } catch (error) {
    // Never leave spawned servers or open log handles behind when startup fails.
    await teardownStack();
    const tail = logTail(path.join(qaDir, "playwright_backend.log"));
    throw new Error(`${error.message}${tail ? `\n--- backend log tail ---\n${tail}` : ""}`);
  }
});

test.afterAll(async () => {
  await teardownStack();
});

test("public home, signup/login, then uploads a PDF and asks a grounded question in a real browser", async ({ page }) => {
  const pageErrors = [];
  page.on("pageerror", (err) => pageErrors.push(err?.stack || String(err)));
  await page.addInitScript((id) => localStorage.setItem("documind_session_id", id), sessionId);

  // 1. The root route is the public Home Page; chat is protected.
  await page.goto(proxyUrl);
  await expect(page.getByRole("heading", { name: /Ask your documents/ })).toBeVisible();
  await expect(page.getByRole("link", { name: "Sign up" }).first()).toBeVisible();
  await page.screenshot({ path: path.join(qaDir, "task5_home_desktop.png"), fullPage: true });
  await page.setViewportSize({ width: 768, height: 1024 });
  await page.screenshot({ path: path.join(qaDir, "task5_home_tablet.png"), fullPage: true });
  await page.setViewportSize({ width: 390, height: 844 });
  await page.screenshot({ path: path.join(qaDir, "task5_home_mobile.png"), fullPage: true });
  await page.getByRole("button", { name: "Open menu" }).click();
  await page.screenshot({ path: path.join(qaDir, "task5_home_mobile_menu.png"), fullPage: true });
  await page.setViewportSize({ width: 1280, height: 900 });

  // 2. Create and verify an account. The public signup response is neutral (no token,
  //    no session); the local test-only capture in tests/e2e_server.py supplies the token.
  const email = uniqueEmail("smoke");
  const password = "CorrectHorseBatteryStaple42";
  await page.goto(`${proxyUrl}/signup`);
  await page.screenshot({ path: path.join(qaDir, "task5_signup.png"), fullPage: true });
  await page.fill("#signup-email", email);
  await page.fill("#signup-password", password);
  await page.fill("#signup-password-confirm", password);
  const [signupResponse] = await Promise.all([
    page.waitForResponse((r) => r.url().includes("/auth/signup") && r.request().method() === "POST"),
    page.getByRole("button", { name: "Create account" }).click(),
  ]);
  expect(signupResponse.status()).toBe(201);
  const signupBody = await signupResponse.json();
  expect(signupBody.verification_required).toBe(true);
  expect(signupBody).not.toHaveProperty("verification_token");
  expect(signupBody).not.toHaveProperty("access_token");
  expect(signupBody).not.toHaveProperty("session_id");

  // Wait for the SPA's post-signup navigation before replacing it with the email link.
  await page.waitForURL(/\/verify-email/);
  // Use the legacy query form here so the transition compatibility stays covered; the
  // new tests below use the fragment form that production emails now generate.
  const verificationToken = await capturedEmailToken("verification", email);
  await page.goto(`${proxyUrl}/verify-email?token=${encodeURIComponent(verificationToken)}`);
  await expect(page.getByText("Email verified", { exact: false })).toBeVisible();
  await page.screenshot({ path: path.join(qaDir, "task5_verify_success.png"), fullPage: true });

  // 3. Explicit login. Start with a clean cookie jar (signup deliberately creates no
  //    authenticated session).
  await page.context().clearCookies();
  await page.goto(`${proxyUrl}/login`);
  await page.screenshot({ path: path.join(qaDir, "task5_login_after_logout.png"), fullPage: true });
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
  await page.screenshot({ path: path.join(qaDir, "task5_chat_empty.png"), fullPage: true });

  // Account controls are labelled and reachable by accessible name.
  await expect(page.getByRole("heading", { name: "Account", exact: true })).toBeVisible();
  await expect(page.getByRole("button", { name: "Sign out other devices" })).toBeVisible();
  await expect(page.getByLabel("Current password")).toBeVisible();
  await expect(page.getByLabel("New password")).toBeVisible();
  await expect(page.getByLabel("Password", { exact: true })).toBeVisible();

  // The drop zone must be keyboard-operable (Enter and Space), without opening a
  // native file dialog: intercept the hidden input's click and count it.
  await page.evaluate(() => {
    const input = document.querySelector('input[type="file"]');
    window.__uploadClicks = 0;
    input.click = () => {
      window.__uploadClicks += 1;
    };
  });
  const dropzone = page.getByRole("button", { name: "Upload PDF or DOCX files" });
  await dropzone.focus();
  await dropzone.press("Enter");
  await dropzone.press(" ");
  expect(await page.evaluate(() => window.__uploadClicks)).toBe(2);
  await expect(page.getByRole("textbox", { name: "Your question" })).toBeVisible();
  await expect(page.getByRole("button", { name: "Send" })).toBeVisible();

  // 4. Upload, ask, cite and delete (the original chat coverage).
  await page.locator('input[type="file"]').setInputFiles({
    name: "policy.pdf",
    mimeType: "application/pdf",
    buffer: Buffer.from(PDF_BASE64, "base64"),
  });
  await expect(page.getByText("policy.pdf")).toBeVisible();
  await expect(page.getByText("Ready", { exact: true })).toBeVisible();
  await page.screenshot({ path: path.join(qaDir, "task5_chat_documents_ready.png"), fullPage: true });

  const input = page.locator("#chat-input");
  await expect(input).toBeEnabled();
  await input.fill("How much leave?");
  await page.getByRole("button", { name: "Send" }).click();

  const log = page.getByRole("log", { name: "Conversation" });
  await expect(log).toContainText("Employees get 25 days.");
  await expect(log).toContainText("policy.pdf");
  expect(await log.innerText()).not.toContain("private thoughts");
  await page.screenshot({ path: path.join(qaDir, "task5_chat_answer_sources.png"), fullPage: true });

  // The fake model replies with the exact "not found" sentence for this marker.
  await input.fill("force-fallback: what about something not in the file?");
  await page.getByRole("button", { name: "Send" }).click();
  await expect(log).toContainText("I couldn't find this information");
  await page.screenshot({ path: path.join(qaDir, "task5_chat_fallback.png"), fullPage: true });

  // A reload keeps the documents (refresh cookie) but clears the in-memory chat history.
  await page.reload();
  await expect(page.getByRole("heading", { name: "DocuMind", exact: true })).toBeVisible();
  await expect(page.getByText("policy.pdf")).toBeVisible();
  await page.screenshot({ path: path.join(qaDir, "task5_chat_after_reload.png"), fullPage: true });

  expect(fakeRequests.some((r) => r.path.includes("mbed"))).toBe(true);
  expect(fakeRequests.some((r) => r.path.includes("generateContent"))).toBe(true);

  const docsSection = page.locator("section[aria-labelledby='docs-title']");
  await expect(docsSection.getByText("policy.pdf")).toBeVisible();
  await docsSection.getByRole("button", { name: "Delete policy.pdf" }).click();
  await docsSection.getByRole("button", { name: "Yes, delete" }).click();
  await expect(docsSection.getByText("No documents yet. Upload one to get started.")).toBeVisible();
  await page.screenshot({ path: path.join(qaDir, "task5_chat_deleted.png"), fullPage: true });

  // Regression guard for the login/signup Rules-of-Hooks violation: a successful login must
  // not raise an uncaught React render error.
  expect(pageErrors, pageErrors.join("\n")).toEqual([]);
});

test("logout revokes the session, clears both auth cookies, blocks protected pages and login still works", async ({ page }) => {
  const email = uniqueEmail("logout");
  const password = "CorrectHorseBatteryStaple42";

  await signupAndVerify(page, email, password);
  const loginResponse = await loginThroughUi(page, email, password);
  expect(loginResponse.status()).toBe(200);
  await page.waitForURL(/\/chat/);
  await expect(page.getByRole("heading", { name: "DocuMind", exact: true })).toBeVisible();

  const before = await page.context().cookies();
  const refresh = before.find((cookie) => cookie.name === "documind_refresh");
  const csrf = before.find((cookie) => cookie.name === "documind_csrf");
  expect(refresh?.value).toBeTruthy();
  expect(csrf?.value).toBeTruthy();

  await page.getByRole("button", { name: "Log out" }).click();
  await page.waitForURL(/\/login/);

  // Both the HttpOnly refresh cookie and the readable CSRF cookie are gone.
  const after = await page.context().cookies();
  expect(
    after.filter((cookie) => /^documind_(refresh|csrf)$/.test(cookie.name))
  ).toEqual([]);

  // Protected routes stay blocked after logout and after a reload (no silent re-login).
  await page.goto(`${proxyUrl}/chat`);
  await page.waitForURL(/\/login/);
  await page.reload();
  await expect(page.getByRole("button", { name: "Sign in" })).toBeVisible();

  // A stolen refresh token must not mint a new session after logout. The CSRF pair is
  // replayed too so this checks revocation, not just cookie deletion.
  const replay = await fetch(`${backendUrl}/auth/refresh`, {
    method: "POST",
    headers: {
      "X-CSRF-Token": csrf.value,
      Cookie: `documind_refresh=${refresh.value}; documind_csrf=${csrf.value}`,
    },
  });
  expect([401, 403]).toContain(replay.status);

  // Logging in again still works.
  const relogin = await loginThroughUi(page, email, password);
  expect(relogin.status()).toBe(200);
  await page.waitForURL(/\/chat/);
  await expect(page.getByRole("heading", { name: "DocuMind", exact: true })).toBeVisible();
});

test("password reset completes through the UI, invalidates the old password and rejects reused or invalid tokens", async ({ page }) => {
  const email = uniqueEmail("reset");
  const oldPassword = "CorrectHorseBatteryStaple42";
  const newPassword = "NewCorrectHorseBatteryStaple43";

  await signupAndVerify(page, email, oldPassword);

  // Request the reset from the real form; the response must stay non-committal.
  await page.goto(`${proxyUrl}/forgot-password`);
  await page.fill("#forgot-email", email);
  const [resetRequest] = await Promise.all([
    page.waitForResponse(
      (r) =>
        r.url().includes("/auth/request-password-reset") &&
        r.request().method() === "POST"
    ),
    page.getByRole("button", { name: "Send reset link" }).click(),
  ]);
  expect(resetRequest.status()).toBe(200);
  await expect(
    page.getByText("If that account exists, a reset link has been prepared")
  ).toBeVisible();

  const resetToken = await capturedEmailToken("password_reset", email);

  // Complete the reset from the fragment link production now emails.
  await page.goto(`${proxyUrl}/reset-password#token=${encodeURIComponent(resetToken)}`);
  await expect(page).toHaveURL(/\/reset-password$/); // the fragment is stripped
  await page.fill("#reset-password", newPassword);
  await page.fill("#reset-password-confirm", newPassword);
  await page.getByRole("button", { name: "Set new password" }).click();
  await expect(page.getByText("Password changed", { exact: false })).toBeVisible();

  // The old password no longer works.
  await page.goto(`${proxyUrl}/login`);
  await page.fill("#login-email", email);
  await page.fill("#login-password", oldPassword);
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.getByRole("alert")).toContainText(/invalid email or password/i);
  expect(page.url()).toContain("/login");

  // The new password works.
  const newLogin = await loginThroughUi(page, email, newPassword);
  expect(newLogin.status()).toBe(200);
  await page.waitForURL(/\/chat/);
  await expect(page.getByRole("heading", { name: "DocuMind", exact: true })).toBeVisible();

  // Reused and unknown tokens fail safely with the same neutral error. (Expiry is covered
  // by backend tests because the E2E server's 30-minute TTL cannot be shortened per request.)
  for (const token of [resetToken, "not-a-real-reset-token"]) {
    await page.goto(`${proxyUrl}/reset-password#token=${encodeURIComponent(token)}`);
    await page.fill("#reset-password", "AnotherPassword12345!");
    await page.fill("#reset-password-confirm", "AnotherPassword12345!");
    await page.getByRole("button", { name: "Set new password" }).click();
    await expect(page.getByRole("alert")).toContainText(/invalid or has expired/i);
    await expect(page).toHaveURL(/\/reset-password$/);
  }
});

test("documents and chat stay isolated between sessions and users", async ({ browser }) => {
  const password = "CorrectHorseBatteryStaple42";
  const ownerEmail = uniqueEmail("owner");
  const otherEmail = uniqueEmail("other");

  const ownerContext = await browser.newContext();
  const otherContext = await browser.newContext();
  const ownerSecondContext = await browser.newContext();
  const ownerPage = await ownerContext.newPage();
  const otherPage = await otherContext.newPage();
  const ownerSecondPage = await ownerSecondContext.newPage();

  try {
    await signupAndVerify(ownerPage, ownerEmail, password);
    const ownerLogin = await loginThroughUi(ownerPage, ownerEmail, password);
    expect(ownerLogin.status()).toBe(200);
    await ownerPage.waitForURL(/\/chat/);

    const [upload] = await Promise.all([
      ownerPage.waitForResponse(
        (r) =>
          r.url().includes("/documents/upload") && r.request().method() === "POST"
      ),
      ownerPage.locator('input[type="file"]').setInputFiles({
        name: "owner-policy.pdf",
        mimeType: "application/pdf",
        buffer: Buffer.from(PDF_BASE64, "base64"),
      }),
    ]);
    expect(upload.status()).toBe(201);
    const ownerDocumentId = (await upload.json()).documents[0].document_id;
    await expect(ownerPage.getByText("owner-policy.pdf")).toBeVisible();
    await expect(ownerPage.getByText("Ready", { exact: true })).toBeVisible();

    // ---- a different account sees none of it
    await signupAndVerify(otherPage, otherEmail, password);
    const otherLogin = await loginThroughUi(otherPage, otherEmail, password);
    expect(otherLogin.status()).toBe(200);
    await otherPage.waitForURL(/\/chat/);

    await expect(
      otherPage.getByText("No documents yet. Upload one to get started.")
    ).toBeVisible();
    expect(await otherPage.getByText("owner-policy.pdf").count()).toBe(0);

    // The chat box is disabled while the account has no ready documents.
    await expect(otherPage.locator("#chat-input")).toBeDisabled();
    await expect(otherPage.locator("#chat-input")).toHaveAttribute(
      "placeholder",
      "Upload a document first"
    );

    // The same ownership check holds at the HTTP boundary, not just in the rendered list.
    const otherSession = await otherLogin.json();
    const otherHeaders = {
      Authorization: `Bearer ${otherSession.access_token}`,
      "X-Session-ID": otherSession.session_id,
    };

    // Asking as that account must not search the owner's document.
    const otherChat = await otherPage.request.post(`${proxyUrl}/api/chat`, {
      headers: otherHeaders,
      data: { question: "What is the leave policy?" },
    });
    expect(otherChat.status()).toBe(409);
    expect((await otherChat.json()).error.code).toBe("NO_DOCUMENTS");

    const forbiddenGet = await otherPage.request.get(
      `${proxyUrl}/api/documents/${ownerDocumentId}`,
      { headers: otherHeaders }
    );
    expect(forbiddenGet.status()).toBe(404);

    const otherCsrf = (await otherContext.cookies()).find(
      (cookie) => cookie.name === "documind_csrf"
    );
    const forbiddenDelete = await otherPage.request.delete(
      `${proxyUrl}/api/documents/${ownerDocumentId}`,
      { headers: { ...otherHeaders, "X-CSRF-Token": otherCsrf.value } }
    );
    expect(forbiddenDelete.status()).toBe(404);

    // ---- a second login session for the same owner keeps access (no document loss)
    await loginThroughUi(ownerSecondPage, ownerEmail, password);
    await ownerSecondPage.waitForURL(/\/chat/);
    await expect(ownerSecondPage.getByText("owner-policy.pdf")).toBeVisible();

    const ownerSession = await ownerLogin.json();
    const ownerGet = await ownerSecondPage.request.get(
      `${proxyUrl}/api/documents/${ownerDocumentId}`,
      {
        headers: {
          Authorization: `Bearer ${ownerSession.access_token}`,
          "X-Session-ID": ownerSession.session_id,
        },
      }
    );
    expect(ownerGet.status()).toBe(200);
  } finally {
    await ownerContext.close();
    await otherContext.close();
    await ownerSecondContext.close();
  }
});

// Minimal RFC 4226/6238 TOTP for the MFA flow: decode the base32 enrolment secret and
// produce the 6-digit code for a given instant (offsetMs picks the next time-step,
// whose code the server accepts inside its +/-1 step window but has not consumed yet).
function totpCode(secretB32, offsetMs = 0) {
  const alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZ234567";
  const clean = secretB32.toUpperCase().replace(/=+$/, "");
  // Bit-string decode (JS bitwise ops are 32-bit, too narrow for 40-bit base32 chunks).
  const bitString = clean
    .split("")
    .map((ch) => alphabet.indexOf(ch).toString(2).padStart(5, "0"))
    .join("");
  const bytes = [];
  for (let i = 0; i + 8 <= bitString.length; i += 8) {
    bytes.push(parseInt(bitString.slice(i, i + 8), 2));
  }
  const counter = Math.floor((Date.now() + offsetMs) / 1000 / 30);
  const message = Buffer.alloc(8);
  message.writeBigUInt64BE(BigInt(counter));
  const digest = crypto.createHmac("sha1", Buffer.from(bytes)).update(message).digest();
  const offset = digest[digest.length - 1] & 0x0f;
  const value = digest.readUInt32BE(offset) & 0x7fffffff;
  return String(value % 1000000).padStart(6, "0");
}

test("TOTP MFA enrols from the account panel and gates the next login", async ({ page }) => {
  const email = uniqueEmail("mfa");
  const password = "CorrectHorseBatteryStaple42";

  await signupAndVerify(page, email, password);
  const loginResponse = await loginThroughUi(page, email, password);
  expect(loginResponse.status()).toBe(200);
  await page.waitForURL(/\/chat/);

  // Enrol from the Account panel on the chat page.
  await page.getByRole("button", { name: "Set up two-factor authentication" }).click();
  const secretText = page.locator("p.font-mono").first();
  await expect(secretText).toBeVisible();
  const secret = (await secretText.textContent()).trim();
  expect(secret).toMatch(/^[A-Z2-7]+={0,6}$/);
  await page.fill("#mfa-confirm-code", totpCode(secret));
  await page.getByRole("button", { name: "Confirm and enable" }).click();
  await expect(page.getByText("Two-factor authentication enabled.")).toBeVisible();
  await expect(page.getByText(/Enabled\. Signing in will ask for a code/)).toBeVisible();

  await page.getByRole("button", { name: "Log out" }).click();
  await page.waitForURL(/\/login/);

  // Password alone no longer signs in: the page asks for the second factor instead
  // of redirecting, and no access token is stored.
  const challenge = await loginThroughUi(page, email, password);
  expect(challenge.status()).toBe(200);
  const challengeBody = await challenge.json();
  expect(challengeBody.mfa_required).toBe(true);
  expect(challengeBody.access_token).toBeUndefined();
  await expect(page.locator("#login-mfa-code")).toBeVisible();

  // A wrong code is refused with the backend's message; the next-step code succeeds.
  await page.fill("#login-mfa-code", "000000");
  await page.getByRole("button", { name: "Verify code" }).click();
  await expect(page.getByText(/invalid or has expired/)).toBeVisible();

  await page.fill("#login-mfa-code", totpCode(secret, 30_000));
  await page.getByRole("button", { name: "Verify code" }).click();
  await page.waitForURL(/\/chat/);
  await expect(page.getByRole("heading", { name: "DocuMind", exact: true })).toBeVisible();
});

test("public pages stay responsive and keyboard accessible", async ({ page }) => {
  const noOverflow = async () => {
    const overflow = await page.evaluate(
      () => document.documentElement.scrollWidth - window.innerWidth
    );
    expect(overflow).toBeLessThanOrEqual(1);
  };

  // Responsive overflow at the four audited widths.
  for (const width of [320, 390, 768, 1280]) {
    await page.setViewportSize({ width, height: 900 });
    await page.goto(proxyUrl);
    await expect(page.getByRole("heading", { name: /Ask your documents/ })).toBeVisible();
    expect(await page.locator("h1").count()).toBe(1);
    await noOverflow();
  }

  // Mobile menu: opens by keyboard, moves focus inside, Escape returns focus.
  await page.setViewportSize({ width: 390, height: 844 });
  await page.goto(proxyUrl);
  const menuButton = page.getByRole("button", { name: "Open menu" });
  await menuButton.focus();
  await page.keyboard.press("Enter");
  await expect(page.getByRole("button", { name: "Close menu" })).toHaveAttribute(
    "aria-expanded",
    "true"
  );
  await expect(
    page.locator("#mobile-menu").getByRole("link", { name: "Features" })
  ).toBeFocused();
  await page.keyboard.press("Escape");
  await expect(page.getByRole("button", { name: "Open menu" })).toBeFocused();

  // Skip link is the first anchor in the DOM and moves focus to the main landmark.
  await page.goto(proxyUrl);
  expect(
    await page.evaluate(() => document.querySelector("a")?.getAttribute("href"))
  ).toBe("#main-content");
  const skipLink = page.getByRole("link", { name: "Skip to content" });
  await skipLink.focus();
  await expect(skipLink).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(page.locator("#main-content")).toBeFocused();

  // Auth forms: one h1, labelled fields, described validation errors, no overflow.
  await page.goto(`${proxyUrl}/login`);
  expect(await page.locator("h1").count()).toBe(1);
  await expect(page.getByLabel("Email")).toBeVisible();
  await expect(page.getByLabel("Password")).toBeVisible();
  await page.fill("#login-email", "not-an-email");
  await page.fill("#login-password", "x");
  await page.getByRole("button", { name: "Sign in" }).click();
  await expect(page.locator("#login-email")).toHaveAttribute("aria-invalid", "true");
  await expect(page.locator("#login-email")).toHaveAttribute(
    "aria-describedby",
    "login-email-error"
  );
  for (const width of [320, 390, 768, 1280]) {
    await page.setViewportSize({ width, height: 900 });
    await page.goto(`${proxyUrl}/login`);
    await noOverflow();
  }
  await page.goto(`${proxyUrl}/signup`);
  await expect(page.getByLabel("Email")).toBeVisible();
  await noOverflow();
});

// U2 regression: an HTTP 401 from account deletion must clear stale auth state and
// redirect to /login with the expired-session notice. The delete request is
// intercepted and fulfilled locally, so no real account is deleted.
test("account deletion with an expired session (401) clears auth and redirects to login", async ({ page }) => {
  const email = uniqueEmail("del401");
  const password = "CorrectHorseBatteryStaple42";

  await signupAndVerify(page, email, password);
  const loginResponse = await loginThroughUi(page, email, password);
  expect(loginResponse.status()).toBe(200);
  await page.waitForURL(/\/chat/);

  let deleteAttempts = 0;
  await page.route("**/auth/account/delete", async (route) => {
    deleteAttempts += 1;
    await route.fulfill({
      status: 401,
      contentType: "application/json",
      body: JSON.stringify({
        error: { code: "AUTH_REQUIRED", message: "Sign in to continue." },
      }),
    });
  });

  await page.fill("#delete-password", password);
  await page.getByRole("button", { name: "Delete account" }).click();
  await page.getByRole("button", { name: "Yes, delete my account" }).click();

  await page.waitForURL(/\/login/);
  expect(deleteAttempts).toBeGreaterThanOrEqual(1);
  await expect(
    page.getByText("Your session has expired. Please sign in again.")
  ).toBeVisible();
});

// U2 regression: a non-401 account-deletion failure preserves the authenticated
// session (no clearing, no login redirect, no expired-session notice).
test("account deletion with a non-401 failure preserves the authenticated session", async ({ page }) => {
  const email = uniqueEmail("del400");
  const password = "CorrectHorseBatteryStaple42";

  await signupAndVerify(page, email, password);
  const loginResponse = await loginThroughUi(page, email, password);
  expect(loginResponse.status()).toBe(200);
  await page.waitForURL(/\/chat/);

  let deleteAttempts = 0;
  await page.route("**/auth/account/delete", async (route) => {
    deleteAttempts += 1;
    await route.fulfill({
      status: 400,
      contentType: "application/json",
      body: JSON.stringify({
        error: { code: "INVALID_CREDENTIALS", message: "Current password is incorrect." },
      }),
    });
  });

  await page.fill("#delete-password", password);
  await page.getByRole("button", { name: "Delete account" }).click();
  await page.getByRole("button", { name: "Yes, delete my account" }).click();

  await expect(page.getByText("Current password is incorrect.")).toBeVisible();
  expect(deleteAttempts).toBeGreaterThanOrEqual(1);
  expect(page.url()).toMatch(/\/chat/);
  await expect(
    page.getByText("Your session has expired. Please sign in again.")
  ).toHaveCount(0);
});

// Interceptor regression: a protected-resource 401 whose refresh also fails must
// preserve the expiry notice through the login redirect (context-held notice).
test("interceptor-initiated expiry notice survives the protected-route redirect", async ({ page }) => {
  const email = uniqueEmail("del401i");
  const password = "CorrectHorseBatteryStaple42";

  await signupAndVerify(page, email, password);
  const loginResponse = await loginThroughUi(page, email, password);
  expect(loginResponse.status()).toBe(200);
  await page.waitForURL(/\/chat/);

  // Upload first (existing pattern): the chat input only enables once a document is ready.
  await page.locator('input[type="file"]').setInputFiles({
    name: "policy.pdf",
    mimeType: "application/pdf",
    buffer: Buffer.from(PDF_BASE64, "base64"),
  });
  await expect(page.getByText("policy.pdf")).toBeVisible();
  await expect(page.getByText("Ready", { exact: true })).toBeVisible();

  let chatAttempts = 0;
  let refreshAttempts = 0;
  await page.route("**/api/chat", async (route) => {
    if (route.request().method() !== "POST") return route.continue();
    chatAttempts += 1;
    await route.fulfill({
      status: 401,
      contentType: "application/json",
      body: JSON.stringify({
        error: { code: "AUTH_REQUIRED", message: "Sign in to continue." },
      }),
    });
  });
  await page.route("**/api/auth/refresh", async (route) => {
    if (route.request().method() !== "POST") return route.continue();
    refreshAttempts += 1;
    await route.fulfill({
      status: 401,
      contentType: "application/json",
      body: JSON.stringify({
        error: { code: "REFRESH_TOKEN_EXPIRED", message: "Refresh token expired." },
      }),
    });
  });

  await page.fill("#chat-input", "hello");
  await page.getByRole("button", { name: "Send" }).click();

  await page.waitForURL(/\/login/);
  expect(chatAttempts).toBeGreaterThanOrEqual(1);
  expect(refreshAttempts).toBeGreaterThanOrEqual(1);
  await expect(page.getByText("Your session expired. Sign in again.")).toBeVisible();
});
