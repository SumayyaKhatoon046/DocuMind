import { useCallback, useEffect, useRef, useState } from "react";
import { sendChatQuestion } from "../services/api.js";
import { chatErrorMessage, isRetryable } from "../utils/chatErrors.js";

// Chat history lives only in React state: a page reload starts a fresh conversation.
// Message shapes:
//   { id, role: "user",      text }
//   { id, role: "assistant", text, sources: [...] }
//   { id, role: "error",     text, question, retryable, userMessageId }
let counter = 0;
const newId = () => `m${Date.now()}-${counter++}`;

export default function useChat() {
  const [messages, setMessages] = useState([]);
  const [sending, setSending] = useState(false);
  const busy = useRef(false); // blocks a second request even if two clicks arrive in one tick
  const mounted = useRef(true);

  useEffect(() => {
    mounted.current = true;
    return () => {
      mounted.current = false;
    };
  }, []);

  const ask = useCallback(async (rawQuestion) => {
    const question = rawQuestion.trim();
    if (!question || busy.current) return;
    busy.current = true;
    setSending(true);

    const userId = newId();
    setMessages((prev) => [...prev, { id: userId, role: "user", text: question }]);
    try {
      const data = await sendChatQuestion(question);
      if (mounted.current) {
        setMessages((prev) => [
          ...prev,
          { id: newId(), role: "assistant", text: data.answer, sources: data.sources ?? [] },
        ]);
      }
    } catch (err) {
      if (mounted.current) {
        setMessages((prev) => [
          ...prev,
          {
            id: newId(),
            role: "error",
            text: chatErrorMessage(err),
            question,
            retryable: isRetryable(err),
            userMessageId: userId,
          },
        ]);
      }
    } finally {
      busy.current = false;
      if (mounted.current) setSending(false);
    }
  }, []);

  // "Try again" on an error bubble: drop the failed attempt (error + its question), then ask again.
  const retry = useCallback(
    (errorMessage) => {
      setMessages((prev) =>
        prev.filter((m) => m.id !== errorMessage.id && m.id !== errorMessage.userMessageId)
      );
      ask(errorMessage.question);
    },
    [ask]
  );

  return { messages, sending, ask, retry };
}
