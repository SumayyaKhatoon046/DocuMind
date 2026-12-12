import { Navigate, useLocation } from "react-router-dom";
import { useAuth } from "../auth/AuthContext.jsx";
import { protectedRouteDecision } from "../protectedRoute.js";

// Guards a route: shows a loading state while the initial silent refresh runs,
// redirects unauthenticated users to /login, and remembers the intended destination.
export default function ProtectedRoute({ children }) {
  const { loading, isAuthenticated } = useAuth();
  const location = useLocation();

  const decision = protectedRouteDecision({ loading, isAuthenticated, location });

  if (decision.kind === "loading") {
    return (
      <main id="main-content" tabIndex={-1} className="mx-auto max-w-3xl px-5 py-14" aria-busy="true">
        <p role="status">Loading…</p>
      </main>
    );
  }

  if (decision.kind === "redirect") {
    return <Navigate to={decision.to} state={decision.state} replace />;
  }

  return children;
}
