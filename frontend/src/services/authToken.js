// Access tokens stay in memory, not localStorage: a script running in another tab cannot
// read them, and a page reload forces a silent refresh from the HttpOnly cookie.
let accessToken = null;

export function setAccessToken(value) {
  accessToken = value || null;
}

export function getAccessToken() {
  return accessToken;
}

export function clearAccessToken() {
  accessToken = null;
}
