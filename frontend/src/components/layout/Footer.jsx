import { Link } from "react-router-dom";
import Logo from "../Logo.jsx";

export default function Footer() {
  return (
    <footer className="border-t border-[#31534B] bg-[#071B1A]">
      <div className="mx-auto grid max-w-7xl gap-10 px-4 py-12 sm:px-6 md:grid-cols-4">
        <div className="md:col-span-1">
          <Logo variant="home" />
          <p className="mt-3 text-sm text-[#B9C8C0]">
            Premium, secure RAG assistant for your own documents. Ask questions; get grounded answers with sources.
          </p>
        </div>
        <nav aria-label="Product" className="text-sm">
          <h3 className="font-semibold text-[#F7F4EC]">Product</h3>
          <ul className="mt-3 space-y-2 text-[#B9C8C0]">
            <li><Link to="/#features" className="hover:text-[#E8C982]">Features</Link></li>
            <li><Link to="/#how-it-works" className="hover:text-[#E8C982]">How It Works</Link></li>
            <li><Link to="/#security" className="hover:text-[#E8C982]">Security &amp; Privacy</Link></li>
            <li><Link to="/chat" className="hover:text-[#E8C982]">Open Chat</Link></li>
          </ul>
        </nav>
        <nav aria-label="Account" className="text-sm">
          <h3 className="font-semibold text-[#F7F4EC]">Account</h3>
          <ul className="mt-3 space-y-2 text-[#B9C8C0]">
            <li><Link to="/login" className="hover:text-[#E8C982]">Login</Link></li>
            <li><Link to="/signup" className="hover:text-[#E8C982]">Sign up</Link></li>
            <li><Link to="/forgot-password" className="hover:text-[#E8C982]">Forgot password</Link></li>
          </ul>
        </nav>
        <nav aria-label="Auth pages" className="text-sm">
          <h3 className="font-semibold text-[#F7F4EC]">Get started</h3>
          <ul className="mt-3 space-y-2 text-[#B9C8C0]">
            <li><Link to="/signup" className="hover:text-[#E8C982]">Create account</Link></li>
            <li><Link to="/verify-email" className="hover:text-[#E8C982]">Verify email</Link></li>
            <li><Link to="/login" className="hover:text-[#E8C982]">Sign in</Link></li>
          </ul>
        </nav>
      </div>
      <div className="border-t border-[#31534B] px-4 py-4 text-center text-xs text-[#B9C8C0]">
        © {new Date().getFullYear()} DocuMind. Local-first document chat.
      </div>
    </footer>
  );
}
