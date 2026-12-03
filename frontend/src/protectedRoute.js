// Pure routing decision for ProtectedRoute (no React, no router needed to test).
export function protectedRouteDecision({ loading, isAuthenticated, location }) {
  if (loading) return { kind: "loading" };
  if (!isAuthenticated) {
    const from = {
      pathname: location?.pathname || "/",
      search: location?.search || "",
      hash: location?.hash || "",
    };
    return { kind: "redirect", to: { pathname: "/login" }, state: { from } };
  }
  return { kind: "render" };
}

/** Where to send the user after a successful login. Defaults to protected /chat. */
export function postLoginRedirect(locationState, fallback = "/chat") {
  const from = locationState?.from;
  if (!from) return fallback;
  const pathname = typeof from === "string" ? from : from.pathname;
  const search = typeof from === "string" ? "" : from.search || "";
  const hash = typeof from === "string" ? "" : from.hash || "";
  // Never bounce back to /login (would loop).
  if (!pathname || pathname === "/login") return fallback;
  return `${pathname}${search}${hash}`;
}
