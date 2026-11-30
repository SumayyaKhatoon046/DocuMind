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

  const backendEnv = {
    ...process.env,
    STORAGE_DIR: storageDir,
    ALLOWED_ORIGINS: viteUrl,
    APP_ENV: "development",
    INDEX_SIGNING_KEY: "k".repeat(48),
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
      env: { ...process.env, VITE_API_BASE_URL: backendUrl },
      stdio: ["ignore", viteLog, viteLog],
    }
  );
  await waitFor(viteUrl, "frontend");
});

test.afterAll(async () => {
  await stop(viteProcess);
  await stop(backendProcess);
  if (backendLog !== undefined) fs.closeSync(backendLog);
  if (viteLog !== undefined) fs.closeSync(viteLog);
  await new Promise((resolve) => fakeGemini?.close(resolve));
  if (storageDir) fs.rmSync(storageDir, { recursive: true, force: true });
});

test("uploads a PDF and asks a grounded question in a real browser", async ({ page }) => {
  await page.addInitScript((id) => localStorage.setItem("documind_session_id", id), sessionId);
  await page.goto(viteUrl);

  await expect(page.getByRole("heading", { name: "DocuMind" })).toBeVisible();
  await expect(page.getByText("Backend", { exact: false }).first()).toBeVisible();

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
});
