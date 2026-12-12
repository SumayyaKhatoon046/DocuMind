import { useEffect, useLayoutEffect, useState } from "react";
import { useLocation } from "react-router-dom";
import { extractUrlToken, stripUrlToken } from "./urlToken.js";

/**
 * Read an email-link token from the fragment (preferred) or legacy query string, then
 * immediately replace the current history entry with a token-free URL. The token is kept
 * only in component state for the lifetime of the page; it is never stored or logged.
 */
export function useUrlToken() {
  const location = useLocation();
  const [token, setToken] = useState(() => extractUrlToken(location.hash, location.search).token);

  // A fragment/query-only navigation to an already-mounted page (e.g. opening an
  // emailed link in a tab that is already on /verify-email) does not remount this
  // hook, so the mount-time initializer would keep the empty token forever -- and
  // the strip effect below would then erase the real one from the URL. Pick the
  // token up from the rendered location instead; this runs before consumers submit
  // (their effect depends on the token value), and the strip effect uses the same
  // rendered snapshot, so the value survives in state.
  useEffect(() => {
    if (token) return;
    const arrived = extractUrlToken(location.hash, location.search).token;
    if (arrived) setToken(arrived);
  }, [location.hash, location.search, token]);

  useLayoutEffect(() => {
    const { search, hash } = stripUrlToken(location.hash, location.search);
    if (search === location.search && hash === location.hash) return;
    if (typeof window === "undefined" || !window.history?.replaceState) return;
    // replaceState (not pushState) overwrites the entry that contained the token, so it
    // does not remain in browser history.
    window.history.replaceState(
      window.history.state,
      "",
      `${location.pathname}${search}${hash}`
    );
  }, [location.pathname, location.search, location.hash]);

  return token;
}
