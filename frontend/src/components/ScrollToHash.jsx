import { useEffect } from "react";
import { useLocation } from "react-router-dom";

// React Router's <BrowserRouter> does not scroll to #hash targets on client-side
// navigation (pushState does not trigger native fragment scrolling). This component
// restores that behavior for Navbar, Footer, direct URLs, and links from other routes.
export default function ScrollToHash() {
  const { hash, pathname, key } = useLocation();

  useEffect(() => {
    if (!hash) return;

    let id;
    try {
      id = decodeURIComponent(hash.slice(1));
    } catch {
      return;
    }
    if (!id) return;

    const reduceMotion = window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    const frame = requestAnimationFrame(() => {
      const target = document.getElementById(id);
      if (!target) return;
      target.scrollIntoView({
        behavior: reduceMotion ? "auto" : "smooth",
        block: "start",
      });
    });

    return () => cancelAnimationFrame(frame);
  }, [hash, pathname, key]);

  return null;
}
