import assert from "node:assert/strict";
import { test } from "node:test";
import { postLoginRedirect, protectedRouteDecision } from "../src/protectedRoute.js";

test("loading while the initial silent refresh runs", () => {
  assert.deepEqual(
    protectedRouteDecision({ loading: true, isAuthenticated: false, location: { pathname: "/" } }),
    { kind: "loading" }
  );
  // even if it would otherwise be authenticated
  assert.equal(protectedRouteDecision({ loading: true, isAuthenticated: true, location: {} }).kind, "loading");
});

test("unauthenticated -> redirect to /login preserving intended destination", () => {
  const loc = { pathname: "/documents/42", search: "?tab=sources", hash: "#top" };
  const d = protectedRouteDecision({ loading: false, isAuthenticated: false, location: loc });
  assert.equal(d.kind, "redirect");
  assert.deepEqual(d.to, { pathname: "/login" });
  assert.deepEqual(d.state, { from: { pathname: "/documents/42", search: "?tab=sources", hash: "#top" } });
});

test("authenticated -> render", () => {
  assert.equal(protectedRouteDecision({ loading: false, isAuthenticated: true, location: { pathname: "/" } }).kind, "render");
});

test("postLoginRedirect restores intended destination", () => {
  assert.equal(postLoginRedirect({ from: { pathname: "/x", search: "?a=1", hash: "#h" } }), "/x?a=1#h");
  assert.equal(postLoginRedirect({ from: { pathname: "/x" } }), "/x");
  assert.equal(postLoginRedirect({ from: "/y" }), "/y");
  assert.equal(postLoginRedirect(undefined), "/chat");
  assert.equal(postLoginRedirect({}, "/home"), "/home");
});

test("postLoginRedirect never bounces back to /login (no loop)", () => {
  assert.equal(postLoginRedirect({ from: { pathname: "/login" } }), "/chat");
  assert.equal(postLoginRedirect({ from: "/login" }), "/chat");
});
