// Friendly client-side checks so people get instant feedback. The BACKEND repeats every one
// of these checks (and more): the browser is never trusted.
//
// Limits are resolved once at module load:
//   * VITE_MAX_FILE_MB / VITE_MAX_FILES win when set to a positive number;
//   * otherwise a development build keeps the local 10 MB / 5 files;
//   * otherwise a production build uses the supported 10 MB / 1 file envelope.
// The production default matches render.yaml (MAX_FILE_SIZE_MB). It is the
// largest size the current architecture reliably supports end to end; the
// backend remains authoritative and repeats the same checks.
// Only directly inspectable Vite variables: no aliased env object that could later be
// indexed dynamically. The secret-boundary test enforces this shape.
const ENV = {
  DEV: import.meta.env?.DEV,
  VITE_MAX_FILE_MB: import.meta.env?.VITE_MAX_FILE_MB,
  VITE_MAX_FILES: import.meta.env?.VITE_MAX_FILES,
};

function positiveNumber(value, fallback) {
  const parsed = Number(value);
  return Number.isFinite(parsed) && parsed > 0 ? parsed : fallback;
}

function positiveInteger(value, fallback) {
  const parsed = Math.floor(Number(value));
  return Number.isFinite(parsed) && parsed > 0 ? parsed : fallback;
}

export function resolveLimits(env = ENV) {
  const development = Boolean(env.DEV);
  return {
    maxFileMb: positiveNumber(env.VITE_MAX_FILE_MB, 10),
    maxFiles: positiveInteger(env.VITE_MAX_FILES, development ? 5 : 1),
  };
}

const LIMITS = resolveLimits();
export const MAX_FILE_MB = LIMITS.maxFileMb;
export const MAX_FILES = LIMITS.maxFiles;
export const ACCEPT = ".pdf,.docx";

export function formatBytes(bytes) {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(0)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

// Returns an error message, or null if the selection looks fine against explicit limits.
export function checkFilesWithLimits(files, { maxFileMb, maxFiles }) {
  if (files.length === 0) return "No file was selected.";
  if (files.length > maxFiles) {
    return `Please choose at most ${maxFiles} ${maxFiles === 1 ? "file" : "files"} at a time.`;
  }
  for (const f of files) {
    const name = f.name.toLowerCase();
    if (!name.endsWith(".pdf") && !name.endsWith(".docx")) {
      return `"${f.name}" is not supported. Only PDF and DOCX files can be uploaded.`;
    }
    if (f.size === 0) return `"${f.name}" is empty.`;
    if (f.size > maxFileMb * 1024 * 1024) {
      return `"${f.name}" is ${formatBytes(f.size)}. The limit is ${maxFileMb} MB per file.`;
    }
  }
  return null;
}

// Returns an error message, or null if the selection looks fine.
export function checkFiles(files) {
  return checkFilesWithLimits(files, { maxFileMb: MAX_FILE_MB, maxFiles: MAX_FILES });
}
