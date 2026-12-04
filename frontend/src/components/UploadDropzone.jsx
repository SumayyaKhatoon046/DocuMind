import { useRef, useState } from "react";
import { LoaderCircle, Upload } from "lucide-react";
import { ACCEPT, MAX_FILES, MAX_FILE_MB, checkFiles } from "../utils/files.js";

// A click-to-browse area that also accepts drag-and-drop.
export default function UploadDropzone({ onFiles, uploading, progress }) {
  const inputRef = useRef(null);
  const [dragging, setDragging] = useState(false);
  const [problem, setProblem] = useState(null);

  function handle(fileList) {
    const files = Array.from(fileList);
    const error = checkFiles(files);
    setProblem(error);
    if (!error) onFiles(files);
    if (inputRef.current) inputRef.current.value = ""; // lets the same file be chosen again
  }

  return (
    <div>
      <div
        role="button"
        tabIndex={0}
        aria-disabled={uploading}
        aria-label="Upload PDF or DOCX files"
        onClick={() => !uploading && inputRef.current?.click()}
        onKeyDown={(e) => {
          if ((e.key === "Enter" || e.key === " ") && !uploading) {
            e.preventDefault();
            inputRef.current?.click();
          }
        }}
        onDragOver={(e) => {
          e.preventDefault();
          setDragging(true);
        }}
        onDragLeave={() => setDragging(false)}
        onDrop={(e) => {
          e.preventDefault();
          setDragging(false);
          if (!uploading) handle(e.dataTransfer.files);
        }}
        className={`group flex cursor-pointer flex-col items-center justify-center gap-3 rounded-2xl border-2 border-dashed px-5 py-10 text-center transition-all duration-200 sm:px-6 sm:py-12 ${
          dragging
            ? "border-gold bg-gold/10 shadow-[0_0_0_4px_rgba(232,201,130,0.08)]"
            : "border-home-border bg-bg/40 hover:border-gold/60 hover:bg-elevated/40"
        } ${uploading ? "cursor-wait opacity-80" : ""}`}
      >
        <span
          className={`flex h-14 w-14 items-center justify-center rounded-2xl border transition-colors ${
            dragging
              ? "border-gold/50 bg-gold/10 text-gold"
              : "border-home-border bg-card text-gold group-hover:border-gold/40"
          }`}
        >
          {uploading ? (
            <LoaderCircle className="h-6 w-6 animate-spin" aria-hidden="true" />
          ) : (
            <Upload className="h-6 w-6" aria-hidden="true" />
          )}
        </span>

        <div>
          <p className="text-base font-semibold text-home-text">
            {uploading ? `Uploading… ${progress}%` : "Drop PDF or DOCX files here, or click to choose"}
          </p>
          <p className="mt-1 text-sm leading-relaxed text-home-muted">
            Up to {MAX_FILES} {MAX_FILES === 1 ? "file" : "files"}, {MAX_FILE_MB} MB each. Scanned
            (image-only) PDFs are not supported.
          </p>
        </div>

        {uploading && (
          <div
            className="mt-1 h-1.5 w-full max-w-xs overflow-hidden rounded-full bg-home-border/60"
            role="progressbar"
            aria-valuenow={progress}
            aria-valuemin={0}
            aria-valuemax={100}
          >
            <div
              className="h-full rounded-full bg-gold transition-[width] duration-300"
              style={{ width: `${progress}%` }}
            />
          </div>
        )}
      </div>
      <input
        ref={inputRef}
        type="file"
        multiple
        accept={ACCEPT}
        className="sr-only"
        tabIndex={-1}
        onChange={(e) => handle(e.target.files)}
      />
      {problem && (
        <p role="alert" className="mt-2 text-sm text-[#F3B4A8]">
          {problem}
        </p>
      )}
    </div>
  );
}
