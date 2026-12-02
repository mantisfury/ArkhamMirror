/**
 * API client utilities with automatic authentication header injection.
 *
 * Use these functions instead of raw fetch() to ensure auth tokens are included
 * and handle 401 responses gracefully.
 */

const TOKEN_KEY = 'arkham_token';

// New tabs inherit the most recent selection for this browser profile.
// Once open, each tab has its own copy, including duplicated tabs.
let caseKey: string | null = null;

export function initializeCaseSelection(userId: string | null) {
  caseKey = userId && 'arkham_case_' + userId;
  if (!caseKey || sessionStorage.getItem(caseKey) !== null) return;
  const previous = localStorage.getItem(caseKey);
  if (previous !== null) sessionStorage.setItem(caseKey, previous);
}

export function currentCaseSelection() {
  return caseKey ? sessionStorage.getItem(caseKey) : null;
}

export function rememberCaseSelection(userId: string, projectId: string | null) {
  if (caseKey !== 'arkham_case_' + userId) return;
  const selection = projectId ?? 'global';
  sessionStorage.setItem(caseKey, selection);
  localStorage.setItem(caseKey, selection);
}

/** Send a session token only to this installation's API. */
export function authenticatedFetch(url: string, options: RequestInit = {}): Promise<Response> {
  const target = new URL(url, window.location.href);
  if (target.origin !== window.location.origin || !target.pathname.startsWith('/api/')) {
    throw new Error('This request must use the local application API.');
  }
  const headers = new Headers(options.headers);
  const selection = currentCaseSelection();
  if (selection !== null) headers.set('X-Arkham-Project', selection);
  const token = localStorage.getItem(TOKEN_KEY);
  if (token) headers.set('Authorization', `Bearer ${token}`);
  return fetch(target, { ...options, headers, mode: 'same-origin' });
}

/**
 * Fetch wrapper that automatically includes auth token and handles 401 responses.
 */
export async function apiFetch(
  url: string,
  options: RequestInit = {}
): Promise<Response> {
  const headers = new Headers(options.headers);

  // Set Content-Type for JSON if not FormData
  if (!headers.has('Content-Type') && !(options.body instanceof FormData)) {
    headers.set('Content-Type', 'application/json');
  }

  const response = await authenticatedFetch(url, { ...options, headers });

  // Handle 401 Unauthorized - token expired or invalid
  if (response.status === 401) {
    localStorage.removeItem(TOKEN_KEY);
    // Only redirect if not already on auth pages
    if (!window.location.pathname.startsWith('/login') &&
        !window.location.pathname.startsWith('/setup')) {
      window.location.href = '/login';
    }
  }

  return response;
}

/** Save a first-party document attachment without navigating to a bearer-protected URL. */
export async function apiDownload(url: string, expectedExtension?: string, fallbackFilename?: string): Promise<void> {
  const response = await apiFetch(url, { cache: 'no-store' });
  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    throw new Error(error.detail || `Download failed (HTTP ${response.status})`);
  }

  const disposition = response.headers.get('Content-Disposition') || '';
  const filename = /^attachment;\s*filename="?([\w-]+\.(?:html|pdf|md|json|txt|docx|csv|xlsx|zip))"?$/i.exec(disposition)?.[1] || fallbackFilename;
  if (!filename) throw new Error('The server did not return a document attachment.');
  if (expectedExtension && !filename.endsWith(`.${expectedExtension}`)) {
    throw new Error('The export format changed. Export the document again.');
  }

  const blobUrl = URL.createObjectURL(new Blob([await response.blob()], { type: 'application/octet-stream' }));
  const link = document.createElement('a');
  link.href = blobUrl;
  link.download = filename;
  document.body.appendChild(link);
  try {
    link.click();
  } finally {
    link.remove();
    // Allow the browser download handler time to acquire the blob.
    window.setTimeout(() => URL.revokeObjectURL(blobUrl), 1000);
  }
}

/**
 * GET request with JSON response.
 */
export async function apiGet<T>(url: string): Promise<T> {
  const res = await apiFetch(url);
  if (!res.ok) {
    const error = await res.json().catch(() => ({ detail: `HTTP ${res.status}` }));
    throw new Error(error.detail || `API error: ${res.status}`);
  }
  return res.json();
}

/**
 * POST request with JSON body and response.
 */
export async function apiPost<T>(url: string, data?: unknown): Promise<T> {
  const res = await apiFetch(url, {
    method: 'POST',
    body: data ? JSON.stringify(data) : undefined,
  });
  if (!res.ok) {
    const error = await res.json().catch(() => ({ detail: `HTTP ${res.status}` }));
    throw new Error(error.detail || `API error: ${res.status}`);
  }
  return res.json();
}

/**
 * PUT request with JSON body and response.
 */
export async function apiPut<T>(url: string, data: unknown): Promise<T> {
  const res = await apiFetch(url, {
    method: 'PUT',
    body: JSON.stringify(data),
  });
  if (!res.ok) {
    const error = await res.json().catch(() => ({ detail: `HTTP ${res.status}` }));
    throw new Error(error.detail || `API error: ${res.status}`);
  }
  return res.json();
}

/**
 * PATCH request with JSON body and response.
 */
export async function apiPatch<T>(url: string, data: unknown): Promise<T> {
  const res = await apiFetch(url, {
    method: 'PATCH',
    body: JSON.stringify(data),
  });
  if (!res.ok) {
    const error = await res.json().catch(() => ({ detail: `HTTP ${res.status}` }));
    throw new Error(error.detail || `API error: ${res.status}`);
  }
  return res.json();
}

/**
 * DELETE request.
 */
export async function apiDelete<T = void>(url: string): Promise<T> {
  const res = await apiFetch(url, { method: 'DELETE' });
  if (!res.ok) {
    const error = await res.json().catch(() => ({ detail: `HTTP ${res.status}` }));
    throw new Error(error.detail || `API error: ${res.status}`);
  }
  // Some DELETE endpoints return data, some don't
  const text = await res.text();
  return text ? JSON.parse(text) : (undefined as T);
}

/**
 * Upload file(s) with multipart form data.
 */
export async function apiUpload<T>(
  url: string,
  formData: FormData
): Promise<T> {
  const res = await apiFetch(url, {
    method: 'POST',
    body: formData,
    // Don't set Content-Type - browser will set it with boundary
  });
  if (!res.ok) {
    const error = await res.json().catch(() => ({ detail: `HTTP ${res.status}` }));
    throw new Error(error.detail || `Upload failed: ${res.status}`);
  }
  return res.json();
}

/**
 * Check if user is currently authenticated (has valid token).
 */
export function isAuthenticated(): boolean {
  return !!localStorage.getItem(TOKEN_KEY);
}

/**
 * Get the current auth token.
 */
export function getToken(): string | null {
  return localStorage.getItem(TOKEN_KEY);
}

/**
 * Clear auth token (logout).
 */
export function clearToken(): void {
  localStorage.removeItem(TOKEN_KEY);
}
