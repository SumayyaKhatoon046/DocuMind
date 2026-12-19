import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { postLoginRedirect, protectedRouteDecision } from "../src/protectedRoute.js";
import { submitLogin } from "../src/auth/formFlows.js";

// Phase-2 routing: "/" is public Home; "/chat" is protected ChatPage.
test("protected target redirects to /login then returns to /chat", () => {
  const loc = { pathname: "/chat", search: "", hash: "" };
  const d = protectedRouteDecision({ loading: false, isAuthenticated: false, location: loc });
  assert.equal(d.kind, "redirect");
  assert.deepEqual(d.to, { pathname: "/login" });
  assert.deepEqual(d.state, { from: { pathname: "/chat", search: "", hash: "" } });
  // after login, restored to /chat
  assert.equal(postLoginRedirect(d.state, "/chat"), "/chat");
});

test("post-login fallback is /chat; preserves intended destination; no /login loop", () => {
  assert.equal(postLoginRedirect(undefined), "/chat");
  assert.equal(postLoginRedirect({}, "/chat"), "/chat");
  assert.equal(postLoginRedirect({ from: { pathname: "/chat", search: "?x=1" } }), "/chat?x=1");
  assert.equal(postLoginRedirect({ from: { pathname: "/login" } }), "/chat");
});

test("submitLogin default fallback redirect is /chat; preserved `from`", async () => {
  const r1 = await submitLogin({ values: { email: "a@example.com", password: "pw" }, login: async () => {} });
  assert.equal(r1.ok, true);
  assert.equal(r1.redirect, "/chat");
  const r2 = await submitLogin({ values: { email: "a@example.com", password: "pw" }, login: async () => {}, from: { pathname: "/chat", search: "?tab=x" } });
  assert.equal(r2.redirect, "/chat?tab=x");
});

test("loading while initial refresh; render when authenticated", () => {
  assert.equal(protectedRouteDecision({ loading: true, isAuthenticated: true, location: {} }).kind, "loading");
  assert.equal(protectedRouteDecision({ loading: false, isAuthenticated: true, location: {} }).kind, "render");
});

test("protected /account redirects to /login then returns to /account", () => {
  const loc = { pathname: "/account", search: "", hash: "" };
  const d = protectedRouteDecision({ loading: false, isAuthenticated: false, location: loc });
  assert.equal(d.kind, "redirect");
  assert.deepEqual(d.to, { pathname: "/login" });
  assert.deepEqual(d.state, { from: { pathname: "/account", search: "", hash: "" } });
  assert.equal(postLoginRedirect(d.state, "/chat"), "/account");
  assert.equal(
    protectedRouteDecision({ loading: false, isAuthenticated: true, location: loc }).kind,
    "render"
  );
});

test("account settings live on their own page, not inside /chat", () => {
  const app = readFileSync(new URL("../src/App.jsx", import.meta.url), "utf8");
  assert.match(app, /path="\/account"/);
  assert.match(app, /<AccountPage \/>/);

  const chat = readFileSync(new URL("../src/pages/ChatPage.jsx", import.meta.url), "utf8");
  assert.doesNotMatch(chat, /AccountPanel/);
  assert.doesNotMatch(chat, /System status/);
  assert.match(chat, /to="\/account"/);

  const account = readFileSync(new URL("../src/pages/AccountPage.jsx", import.meta.url), "utf8");
  assert.match(account, /<AccountPanel \/>/);
});
