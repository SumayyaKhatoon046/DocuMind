// Email-link token handling.
//
// New links put the token in the URL fragment (#token=...), which is never sent to the
// server, kept out of the Referer header, and usually absent from logs. Legacy links used
// ?token=..., so both forms are read during the transition. The caller rewrites the
// address bar with history.replaceState after extraction; nothing here persists a token
// and nothing here logs one.

const TOKEN = "token";

function params(raw) {
  try {
    return new URLSearchParams(raw || "");
  } catch {
    return null;
  }
}

function withoutPrefix(value, prefix) {
  const raw = typeof value === "string" ? value : "";
  return raw.startsWith(prefix) ? raw.slice(prefix.length) : raw;
}

function sanitize(value) {
  if (typeof value !== "string") return "";
  const trimmed = value.trim();
  if (!trimmed) return "";
  // Tokens are opaque URL-safe strings. Reject anything outside that alphabet (spaces,
  // control characters, leftover percent escapes, Unicode replacement characters, etc.)
  // so a malformed link is never submitted.
  if (!/^[A-Za-z0-9._~-]+$/.test(trimmed)) return "";
  return trimmed;
}

export function extractUrlToken(hash, search) {
  const fragment = params(withoutPrefix(hash, "#"));
  const fragmentToken = fragment ? sanitize(fragment.get(TOKEN)) : "";
  const query = params(withoutPrefix(search, "?"));
  const queryToken = query ? sanitize(query.get(TOKEN)) : "";

  // Prefer a valid fragment token. Only fall back to the legacy query parameter when the
  // fragment does not carry one.
  const token = fragmentToken || queryToken || "";
  return {
    token,
    fromFragment: Boolean(fragmentToken),
    fromQuery: !fragmentToken && Boolean(queryToken),
  };
}

function removeToken(value, prefix) {
  const raw = withoutPrefix(value, prefix);
  const parsed = params(raw);
  if (!parsed || !parsed.has(TOKEN)) {
    return typeof value === "string" ? value : "";
  }
  parsed.delete(TOKEN);
  const next = parsed.toString();
  return next ? `${prefix}${next}` : "";
}

/** Return the URL search/hash with any token value removed, preserving other parameters. */
export function stripUrlToken(hash, search) {
  return {
    search: removeToken(search, "?"),
    hash: removeToken(hash, "#"),
  };
}
