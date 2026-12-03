import { Link } from "react-router-dom";
import { ArrowRight, FileText, Sparkles } from "lucide-react";
import { useAuth } from "../../auth/AuthContext.jsx";

export default function Hero() {
  const { isAuthenticated, loading } = useAuth();
  const authed = !loading && isAuthenticated;
  const primaryTo = authed ? "/chat" : "/signup";
  const primaryLabel = authed ? "Open Chat" : "Get started";

  return (
    <section className="relative overflow-hidden border-b border-[#31534B]">
      <div
        aria-hidden="true"
        className="pointer-events-none absolute inset-0 opacity-[0.06]"
        style={{
          background:
            "radial-gradient(60% 50% at 80% 0%, #E8C982, transparent), radial-gradient(50% 50% at 0% 100%, #16443D, transparent)",
        }}
      />
      <div className="mx-auto max-w-7xl px-4 py-20 sm:px-6 md:py-28">
        <div className="max-w-3xl">
          <p className="inline-flex items-center gap-2 rounded-full border border-[#31534B] bg-[#103632] px-3 py-1 text-xs font-medium text-[#E8C982]">
            <Sparkles className="h-3.5 w-3.5" aria-hidden="true" /> Premium AI knowledge assistant
          </p>
          <h1 className="mt-5 font-serif text-4xl leading-tight tracking-tight text-[#F7F4EC] sm:text-5xl md:text-6xl">
            Ask your documents. Get answers you can trust.
          </h1>
          <p className="mt-6 max-w-2xl text-lg text-[#B9C8C0]">
            DocuMind turns your PDFs and Word files into a private, source-cited assistant. Upload, ask, and receive
            grounded answers with document name, page or section, and a relevant snippet — only from your own materials.
          </p>
          <div className="mt-9 flex flex-col gap-3 sm:flex-row">
            <Link
              to={primaryTo}
              className="inline-flex items-center justify-center gap-2 rounded-lg bg-[#E8C982] px-6 py-3 font-semibold text-[#071B1A] transition-colors hover:bg-[#F4DCA5]"
            >
              {primaryLabel} <ArrowRight className="h-4 w-4" aria-hidden="true" />
            </Link>
            {!authed && (
              <Link
                to="/login"
                className="inline-flex items-center justify-center gap-2 rounded-lg border border-[#31534B] px-6 py-3 font-semibold text-[#F7F4EC] transition-colors hover:border-[#E8C982] hover:text-[#E8C982]"
              >
                Login
              </Link>
            )}
          </div>
          <ul className="mt-10 flex flex-wrap gap-x-6 gap-y-2 text-sm text-[#B9C8C0]">
            <li className="inline-flex items-center gap-2"><FileText className="h-4 w-4 text-[#E8C982]" aria-hidden="true" /> PDF &amp; DOCX</li>
            <li className="inline-flex items-center gap-2"><FileText className="h-4 w-4 text-[#E8C982]" aria-hidden="true" /> Source citations</li>
            <li className="inline-flex items-center gap-2"><FileText className="h-4 w-4 text-[#E8C982]" aria-hidden="true" /> Private by default</li>
          </ul>
        </div>
      </div>
    </section>
  );
}
