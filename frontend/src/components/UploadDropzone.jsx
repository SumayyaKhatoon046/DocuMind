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
        className={`flex cursor-pointer flex-col items-center gap-2 border border-dashed px-5 py-8 text-center ${
          dragging ? "border-teal bg-teal/10" : "border-ink-soft bg-white/60"
        } ${uploading ? "cursor-wait opacity-70" : ""}`}
      >
        {uploading ? (
          <LoaderCircle className="h-6 w-6 animate-spin text-ink-soft" aria-hidden="true" />
        ) : (
          <Upload className="h-6 w-6 text-ink-soft" aria-hidden="true" />
        )}
        <p className="font-medium">
          {uploading ? `Uploading… ${progress}%` : "Drop PDF or DOCX files here, or click to choose"}
        </p>
        <p className="text-sm text-ink-soft">
          Up to {MAX_FILES} files, {MAX_FILE_MB} MB each. Scanned (image-only) PDFs are not supported.
        </p>
        {uploading && (
          <div className="mt-1 h-1.5 w-full max-w-xs bg-line" role="progressbar" aria-valuenow={progress} aria-valuemin={0} aria-valuemax={100}>
            <div className="h-full bg-teal" style={{ width: `${progress}%` }} />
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
        <p role="alert" className="mt-2 text-sm text-brick">
          {problem}
        </p>
      )}
    </div>
  );
}
