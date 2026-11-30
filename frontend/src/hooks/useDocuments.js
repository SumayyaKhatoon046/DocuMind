import { useCallback, useEffect, useRef, useState } from "react";
import { deleteDocument, errorMessage, listDocuments, uploadDocuments } from "../services/api.js";

const POLL_MS = 2000;
const isBusy = (d) => d.status === "uploaded" || d.status === "processing";

// Keeps the document list in sync with the backend and polls while anything is processing.
export default function useDocuments() {
  const [documents, setDocuments] = useState([]);
  const [loading, setLoading] = useState(true);
  const [listError, setListError] = useState(null);
  const [uploading, setUploading] = useState(false);
  const [progress, setProgress] = useState(0);
  const [message, setMessage] = useState(null); // { type: "success" | "error", text }
  const mounted = useRef(true);

  const refresh = useCallback(async () => {
    try {
      const docs = await listDocuments();
      if (!mounted.current) return;
      setDocuments(docs);
      setListError(null);
    } catch (err) {
      if (mounted.current) setListError(errorMessage(err));
    } finally {
      if (mounted.current) setLoading(false);
    }
  }, []);

  useEffect(() => {
    mounted.current = true;
    refresh();
    return () => {
      mounted.current = false;
    };
  }, [refresh]);

  // Poll only while something is still being processed, then stop.
  const anyBusy = documents.some(isBusy);
  useEffect(() => {
    if (!anyBusy) return undefined;
    const timer = setInterval(refresh, POLL_MS);
    return () => clearInterval(timer);
  }, [anyBusy, refresh]);

  const upload = useCallback(
    async (files) => {
      setUploading(true);
      setProgress(0);
      setMessage(null);
      try {
        const created = await uploadDocuments(files, setProgress);
        setMessage({
          type: "success",
          text: `${created.length} file${created.length === 1 ? "" : "s"} uploaded. Processing has started.`,
        });
        await refresh();
      } catch (err) {
        setMessage({ type: "error", text: errorMessage(err) });
      } finally {
        if (mounted.current) setUploading(false);
      }
    },
    [refresh]
  );

  const remove = useCallback(
    async (id) => {
      try {
        await deleteDocument(id);
        setMessage({ type: "success", text: "Document deleted." });
      } catch (err) {
        setMessage({ type: "error", text: errorMessage(err) });
      }
      await refresh();
    },
    [refresh]
  );

  return { documents, loading, listError, uploading, progress, message, upload, remove, refresh };
}
