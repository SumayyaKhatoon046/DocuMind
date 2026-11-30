import { useState } from "react";
import { getSessionId } from "../utils/session.js";

export default function useSession() {
  const [sessionId] = useState(() => getSessionId());
  return sessionId;
}
