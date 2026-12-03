import { Cookie, Lock, ShieldCheck, KeyRound } from "lucide-react";
import FeatureCard from "./FeatureCard.jsx";

export default function SecurityPrivacy() {
  return (
    <>
      <div className="max-w-2xl">
        <h2 className="font-serif text-3xl tracking-tight text-[#F7F4EC] sm:text-4xl">Security &amp; Privacy</h2>
        <p className="mt-4 text-[#B9C8C0]">
          Built so your documents and credentials stay protected. No hidden data sharing; answers are grounded only in
          your uploaded materials.
        </p>
      </div>
      <div className="mt-10 grid gap-5 sm:grid-cols-2">
        <FeatureCard icon={Lock} title="Short-lived access tokens">
          Access tokens are kept in memory only — never in localStorage or readable cookies — and sent as a Bearer token.
        </FeatureCard>
        <FeatureCard icon={Cookie} title="HttpOnly refresh cookie">
          Session refresh uses a Secure, HttpOnly, SameSite cookie that JavaScript cannot read.
        </FeatureCard>
        <FeatureCard icon={ShieldCheck} title="CSRF protection">
          State-changing requests require a double-submit CSRF token; credentialed requests only go to your API.
        </FeatureCard>
        <FeatureCard icon={KeyRound} title="Signed, verified indexes">
          Saved document indexes are HMAC-signed and verified before loading; unverified data is never trusted. Ownership
          and session isolation are enforced.
        </FeatureCard>
      </div>
    </>
  );
}
