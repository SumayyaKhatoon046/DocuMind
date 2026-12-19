import { useEffect, useRef, useState } from "react";
import { Link, NavLink } from "react-router-dom";
import { Menu, X } from "lucide-react";
import { useAuth } from "../../auth/AuthContext.jsx";
import Logo from "../Logo.jsx";
import LogoutButton from "../LogoutButton.jsx";

const links = [
  { to: "/#features", label: "Features" },
  { to: "/#how-it-works", label: "How It Works" },
  { to: "/#security", label: "Security" },
];

const goldBtn =
  "inline-flex items-center justify-center rounded-lg bg-[#E8C982] px-4 py-2 text-sm font-semibold text-[#071B1A] transition-colors hover:bg-[#F4DCA5] focus-visible:outline-none";
const ghostBtn =
  "inline-flex items-center justify-center rounded-lg border border-[#31534B] px-4 py-2 text-sm font-semibold text-[#F7F4EC] transition-colors hover:border-[#E8C982] hover:text-[#E8C982]";

export default function Navbar() {
  const { isAuthenticated, loading } = useAuth();
  const [open, setOpen] = useState(false);
  const menuButtonRef = useRef(null);
  const menuRef = useRef(null);
  const authed = !loading && isAuthenticated;

  // Keyboard users land inside the opened menu; Escape closes it and returns focus.
  useEffect(() => {
    if (open) menuRef.current?.querySelector("a, button")?.focus();
  }, [open]);

  function closeMenu(returnFocus = true) {
    setOpen(false);
    if (returnFocus) menuButtonRef.current?.focus();
  }

  return (
    <header className="sticky top-0 z-40 border-b border-[#31534B] bg-[#071B1A]/90 backdrop-blur">
      <nav aria-label="Primary" className="mx-auto flex max-w-7xl items-center justify-between px-4 py-3 sm:px-6">
        <Link to="/" aria-label="DocuMind home" className="flex items-center">
          <Logo variant="home" />
        </Link>

        <ul className="hidden items-center gap-1 md:flex">
          {links.map((l) => (
            <li key={l.to}>
              <NavLink to={l.to} className="rounded-md px-3 py-2 text-sm text-[#B9C8C0] transition-colors hover:text-[#F7F4EC]">
                {l.label}
              </NavLink>
            </li>
          ))}
        </ul>

        <div className="hidden items-center gap-3 md:flex">
          {authed ? (
            <>
              <Link to="/account" className={ghostBtn}>Account</Link>
              <Link to="/chat" className={goldBtn}>Open Chat</Link>
              <LogoutButton
                className="!rounded-lg !border-[#31534B] !text-[#F7F4EC] !px-4 !py-2 !text-sm hover:!border-[#E8C982] hover:!text-[#E8C982] hover:!bg-transparent"
              >
                Log out
              </LogoutButton>
            </>
          ) : (
            <>
              <Link to="/login" className={ghostBtn}>Login</Link>
              <Link to="/signup" className={goldBtn}>Sign up</Link>
            </>
          )}
        </div>

        <button
          ref={menuButtonRef}
          type="button"
          aria-label={open ? "Close menu" : "Open menu"}
          aria-expanded={open}
          aria-controls="mobile-menu"
          onClick={() => (open ? closeMenu(true) : setOpen(true))}
          className="inline-flex items-center justify-center rounded-md border border-[#31534B] p-2 text-[#F7F4EC] md:hidden"
        >
          {open ? <X className="h-5 w-5" aria-hidden="true" /> : <Menu className="h-5 w-5" aria-hidden="true" />}
        </button>
      </nav>

      {open && (
        <div
          id="mobile-menu"
          ref={menuRef}
          onKeyDown={(event) => {
            if (event.key === "Escape") {
              event.preventDefault();
              closeMenu(true);
            }
          }}
          className="border-t border-[#31534B] bg-[#0B2926] px-4 py-4 md:hidden"
        >
          <ul className="flex flex-col gap-1">
            {links.map((l) => (
              <li key={l.to}>
                <NavLink to={l.to} onClick={() => setOpen(false)} className="block rounded-md px-3 py-2 text-sm text-[#B9C8C0] hover:text-[#F7F4EC]">
                  {l.label}
                </NavLink>
              </li>
            ))}
          </ul>
          <div className="mt-4 flex flex-col gap-2">
            {authed ? (
              <>
                <Link to="/account" onClick={() => setOpen(false)} className={`${ghostBtn} w-full`}>Account</Link>
                <Link to="/chat" onClick={() => setOpen(false)} className={`${goldBtn} w-full`}>Open Chat</Link>
                <LogoutButton className="!w-full !justify-center !rounded-lg !border-[#31534B] !text-[#F7F4EC] hover:!border-[#E8C982] hover:!text-[#E8C982] hover:!bg-transparent">Log out</LogoutButton>
              </>
            ) : (
              <>
                <Link to="/login" onClick={() => setOpen(false)} className={`${ghostBtn} w-full`}>Login</Link>
                <Link to="/signup" onClick={() => setOpen(false)} className={`${goldBtn} w-full`}>Sign up</Link>
              </>
            )}
          </div>
        </div>
      )}
    </header>
  );
}
