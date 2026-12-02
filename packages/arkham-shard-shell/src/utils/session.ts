/** One sign-in per browser profile. Never let a previous page use a new
 * account's token, including while a storage event is waiting for delivery.
 * The server independently enforces the revision and both deadlines.
 */
const TOKEN_KEY = 'arkham_token';
const NOTICE = 'arkham_sign_in_notice';
const IDLE = 15 * 60 * 1000;

function metadata(token: string | null) {
  if (!token) return null;
  try {
    const payload = token.split('.')[1].replace(/-/g, '+').replace(/_/g, '/');
    const { jti, exp } = JSON.parse(atob(payload));
    if (typeof jti !== 'string' || !Number.isFinite(exp)) return null;
    return { key: 'arkham_activity_' + jti, expires: exp * 1000 };
  } catch {
    return null;
  }
}

let pageToken = localStorage.getItem(TOKEN_KEY);
let session = metadata(pageToken);
let closing = false;

export function notice() {
  return sessionStorage.getItem(NOTICE);
}

export function beginSession(token: string) {
  const next = metadata(token);
  if (!next) throw new Error('Could not verify the sign-in. Reload the page.');
  if (closing || localStorage.getItem(TOKEN_KEY)) {
    void revoke(token);
    throw new Error('A sign-in is already active. Reload the page.');
  }
  pageToken = token;
  session = next;
  sessionStorage.removeItem(NOTICE);
  localStorage.setItem(next.key, String(Date.now()));
  localStorage.setItem(TOKEN_KEY, token);
}

function authRequest(path: string, token: string, method: 'GET' | 'POST') {
  return fetch('/api/auth/' + path, {
    method, headers: { Authorization: 'Bearer ' + token }, mode: 'same-origin',
    redirect: 'error', cache: 'no-store', keepalive: true, signal: AbortSignal.timeout(8000),
  });
}

async function revoke(token: string): Promise<boolean> {
  try {
    const response = await authRequest('jwt/logout', token, 'POST');
    return response.ok || response.status === 401;
  } catch {
    return false;
  }
}

function mask() {
  // Hide every layer including portals before navigation or a network wait.
  document.body.style.display = 'none';
}

export async function endSession(token = pageToken, reason = 'Signed out.', revoked = false) {
  if (closing || !token || token !== pageToken) return;
  closing = true;
  mask();
  if (localStorage.getItem(TOKEN_KEY) === token) {
    localStorage.removeItem(TOKEN_KEY);
    if (session) localStorage.removeItem(session.key);
    sessionStorage.setItem(NOTICE, reason);
    if (!revoked && session && !(await revoke(token))) {
      sessionStorage.setItem(NOTICE,
        'This browser is locked. Server sign-out could not be confirmed. The sign-in expires after 15 minutes of inactivity.');
    }
  }
  // Discard all component and in-memory case state on every account switch.
  window.location.replace(localStorage.getItem(TOKEN_KEY) ? '/' : '/login');
}

function accountChanged() {
  const stored = localStorage.getItem(TOKEN_KEY);
  if (!closing && stored !== pageToken) {
    closing = true;
    mask();
    window.location.replace(stored ? '/' : '/login');
  }
  return closing;
}

window.addEventListener('storage', event => {
  if (event.key === TOKEN_KEY || event.key === null) accountChanged();
});

export function remaining() {
  if (accountChanged() || !pageToken) return null;
  const now = Date.now();
  const last = session ? Number(localStorage.getItem(session.key)) : 0;
  const expiry = session?.expires ?? 0;
  if (!(last > 0 && last <= now && last + IDLE > now && expiry > now)) {
    void endSession(pageToken, 'Your sign-in expired. Sign in again to continue.', expiry <= now);
    return null;
  }
  return { last, idle: last + IDLE - now, absolute: expiry - now };
}

export function activeToken() {
  return remaining() ? pageToken : null;
}

let lastAttempt = 0;
export async function recordActivity(event: Event) {
  if (!event.isTrusted || document.hidden) return;
  const time = remaining();
  if (!time || !session || !pageToken) return;
  // Throttle acknowledgements across tabs. Only successful requests count.
  const now = Date.now();
  if (now - time.last < 30000 || now - lastAttempt < 10000) return;
  lastAttempt = now;
  const token = pageToken;
  try {
    const res = await authRequest('session/activity', token, 'POST');
    if (token !== activeToken()) return;
    if (res.ok) {
      const last = Math.max(now, Number(localStorage.getItem(session.key)));
      localStorage.setItem(session.key, String(last));
    } else if (res.status === 401 || res.status === 403) {
      void endSession(token, 'Your access changed. Sign in again.', true);
    }
  } catch {
    // Keep the last confirmed deadline. Failed requests cannot extend it.
  }
}

export async function checkAccess(token: string) {
  if (token !== activeToken()) return;
  try {
    const res = await authRequest('me', token, 'GET');
    if (res.status === 401 || res.status === 403) {
      void endSession(token, 'Your access changed. Sign in again.', true);
    }
  } catch {
    // An outage does not renew the idle deadline.
  }
}

// A history entry restored from the back-forward cache must reauthenticate
// from a new page, without briefly displaying a previous user's content.
window.addEventListener('pagehide', mask);
window.addEventListener('pageshow', event => {
  if (event.persisted) window.location.reload();
});
document.addEventListener('visibilitychange', () => {
  if (!document.hidden) remaining();
});
