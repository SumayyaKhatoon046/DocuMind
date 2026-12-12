// Vercel project configuration — the single supported config file for this project.
//
// Vercel's supported programmatic configuration entry point is `vercel.ts`
// (static alternatives are `vercel.json`; there must be exactly one project
// configuration file). All logic — environment validation, the /api rewrite
// generated from RENDER_BACKEND_URL, response headers, and the pinned
// install/build/output commands — lives in ./vercel.config.mjs, which is a
// plain logic module (not itself a Vercel configuration filename) and is
// unit-tested directly. This entry point only re-exports the generated config.
import { buildConfig } from "./vercel.config.mjs";

export const config = buildConfig();
