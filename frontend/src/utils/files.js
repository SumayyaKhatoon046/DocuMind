// Friendly client-side checks so people get instant feedback. The BACKEND repeats every one
// of these checks (and more): the browser is never trusted.
export const MAX_FILE_MB = 10;
export const MAX_FILES = 5;
export const ACCEPT = ".pdf,.docx";

export function formatBytes(bytes) {
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(0)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

// Returns an error message, or null if the selection looks fine.
export function checkFiles(files) {
  if (files.length === 0) return "No file was selected.";
  if (files.length > MAX_FILES) return `Please choose at most ${MAX_FILES} files at a time.`;
  for (const f of files) {
    const name = f.name.toLowerCase();
    if (!name.endsWith(".pdf") && !name.endsWith(".docx")) {
      return `"${f.name}" is not supported. Only PDF and DOCX files can be uploaded.`;
    }
    if (f.size === 0) return `"${f.name}" is empty.`;
    if (f.size > MAX_FILE_MB * 1024 * 1024) {
      return `"${f.name}" is ${formatBytes(f.size)}. The limit is ${MAX_FILE_MB} MB per file.`;
    }
  }
  return null;
}
