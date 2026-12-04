import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";
import { assertVercelApiBaseUrl } from "./build-env.mjs";

// Fail a Vercel build when the baked-in API address is missing or not the same-origin /api
// prefix. Local builds (VERCEL unset) are unaffected. See DEPLOYMENT.md.
assertVercelApiBaseUrl(process.env);

// Tailwind v4 uses this Vite plugin, so no tailwind.config.js or postcss.config.js is needed.
export default defineConfig({
  plugins: [react(), tailwindcss()],
  server: { port: 5173, strictPort: true },
});
