import { Link } from "react-router-dom";
import { BookOpen, FileSearch, Layers, Lock, MessageSquare, Sparkles, ShieldCheck, Zap } from "lucide-react";
import Navbar from "../components/layout/Navbar.jsx";
import Footer from "../components/layout/Footer.jsx";
import Hero from "../components/home/Hero.jsx";
import Section from "../components/home/Section.jsx";
import FeatureCard from "../components/home/FeatureCard.jsx";
import HowItWorksStep from "../components/home/HowItWorksStep.jsx";
import SecurityPrivacy from "../components/home/SecurityPrivacy.jsx";
import { useAuth } from "../auth/AuthContext.jsx";

export default function HomePage() {
  const { isAuthenticated, loading } = useAuth();
  const authed = !loading && isAuthenticated;

  return (
    <div className="home-dark">
      <Navbar />
      <main id="main-content" tabIndex={-1}>
        <Hero />

        {/* Features */}
        <Section id="features">
          <div className="max-w-2xl">
            <h2 className="font-serif text-3xl tracking-tight text-[#F7F4EC] sm:text-4xl">Everything you need</h2>
            <p className="mt-4 text-[#B9C8C0]">A complete, private document-intelligence workflow in one place.</p>
          </div>
          <div className="mt-10 grid gap-5 sm:grid-cols-2 lg:grid-cols-3">
            <FeatureCard icon={FileSearch} title="Grounded answers">
              Answers come only from your uploaded PDFs and DOCX files; if the documents don't contain it, DocuMind says so.
            </FeatureCard>
            <FeatureCard icon={BookOpen} title="Source citations">
              Every answer lists sources: document name, page (PDF) or paragraph section (DOCX), and a relevant snippet.
            </FeatureCard>
            <FeatureCard icon={Layers} title="Smart chunking & retrieval">
              Documents are cleaned, split into overlapping chunks, embedded, and searched for the most relevant passages.
            </FeatureCard>
            <FeatureCard icon={MessageSquare} title="Conversational chat">
              Ask follow-up questions in a simple chat UI; inspect sources; retry or delete documents.
            </FeatureCard>
            <FeatureCard icon={Lock} title="Private & secure">
              Authenticated, ownership-isolated sessions; short-lived tokens; HttpOnly refresh; CSRF; signed indexes.
            </FeatureCard>
            <FeatureCard icon={Zap} title="Fast & reliable">
              Retrieval plus generation with clear loading states, rate-limit handling, and friendly error messages.
            </FeatureCard>
          </div>
        </Section>

        {/* How It Works */}
        <Section id="how-it-works" className="border-y border-[#31534B] bg-[#0B2926]">
          <div className="max-w-2xl">
            <h2 className="font-serif text-3xl tracking-tight text-[#F7F4EC] sm:text-4xl">How it works</h2>
            <p className="mt-4 text-[#B9C8C0]">Three simple steps from file to grounded answer.</p>
          </div>
          <ol className="mt-10 grid gap-5 sm:grid-cols-3">
            <HowItWorksStep number={1} title="Upload">
              Sign in and upload PDF or DOCX files (up to your plan limits). We extract and clean the text.
            </HowItWorksStep>
            <HowItWorksStep number={2} title="Index">
              We chunk the text and create embeddings in a verified, per-user vector index. Watch status until "Ready".
            </HowItWorksStep>
            <HowItWorksStep number={3} title="Ask">
              Ask a question; we retrieve relevant chunks and return a grounded answer with sources — or a clear "not found".
            </HowItWorksStep>
          </ol>
        </Section>

        {/* Security / Privacy */}
        <Section id="security">
          <SecurityPrivacy />
        </Section>

        {/* CTA */}
        <Section className="border-t border-[#31534B]">
          <div className="rounded-2xl border border-[#31534B] bg-gradient-to-br from-[#103632] to-[#0B2926] px-6 py-12 text-center shadow-lg shadow-black/20 sm:px-12">
            <Sparkles className="mx-auto h-7 w-7 text-[#E8C982]" aria-hidden="true" />
            <h2 className="mt-4 font-serif text-3xl tracking-tight text-[#F7F4EC] sm:text-4xl">
              {authed ? "Pick up where you left off" : "Start asking your documents today"}
            </h2>
            <p className="mx-auto mt-4 max-w-xl text-[#B9C8C0]">
              {authed ? "Open your chat and continue." : "Create a free account, verify your email, and upload your first document."}
            </p>
            <div className="mt-8 flex flex-col items-center justify-center gap-3 sm:flex-row">
              {authed ? (
                <Link to="/chat" className="inline-flex items-center justify-center rounded-lg bg-[#E8C982] px-6 py-3 font-semibold text-[#071B1A] transition-colors hover:bg-[#F4DCA5]">
                  Open Chat
                </Link>
              ) : (
                <>
                  <Link to="/signup" className="inline-flex items-center justify-center rounded-lg bg-[#E8C982] px-6 py-3 font-semibold text-[#071B1A] transition-colors hover:bg-[#F4DCA5]">
                    Sign up
                  </Link>
                  <Link to="/login" className="inline-flex items-center justify-center rounded-lg border border-[#31534B] px-6 py-3 font-semibold text-[#F7F4EC] transition-colors hover:border-[#E8C982] hover:text-[#E8C982]">
                    Login
                  </Link>
                </>
              )}
            </div>
          </div>
        </Section>
      </main>
      <Footer />
    </div>
  );
}
