import { useCallback, useEffect, useState } from "react";
import { errorMessage, getHealth } from "../services/api.js";

export default function useHealth() {
  const [state, setState] = useState({ status: "loading", data: null, error: null });

  const check = useCallback(async () => {
    setState({ status: "loading", data: null, error: null });
    try {
      const data = await getHealth();
      setState({ status: "ok", data, error: null });
    } catch (err) {
      setState({ status: "error", data: null, error: errorMessage(err) });
    }
  }, []);

  useEffect(() => {
    check();
  }, [check]);

  return { ...state, check };
}
