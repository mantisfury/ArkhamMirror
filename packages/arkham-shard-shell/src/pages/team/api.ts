import { createContext, useContext, useEffect, useRef, useState } from 'react';
import { authenticatedFetch } from '../../utils/api';

export interface Status {
  enabled: boolean;
  eligible: boolean;
  can_enable: boolean;
  owner: boolean;
  role: 'admin' | 'analyst' | 'viewer';
}

export interface Project { id: string; name: string }
export interface List<T> { items: T[]; total: number }

export const segment = encodeURIComponent;

export async function request<T>(path: string, signal: AbortSignal, method = 'GET', body?: object): Promise<T> {
  const form = body instanceof FormData;
  const response = await authenticatedFetch('/api/team/' + path, {
    method, signal, cache: 'no-store', redirect: 'error',
    headers: body && !form ? { 'Content-Type': 'application/json' } : undefined,
    body: form ? body : body && JSON.stringify(body),
  });
  if (!response.ok) {
    const { detail } = await response.json().catch(() => ({}));
    const message = typeof detail === 'string' ? detail : `Request failed (HTTP ${response.status})`;
    throw new RequestError(response.status, message);
  }
  return response.json();
}

export class RequestError extends Error {
  constructor(readonly status: number, message: string) { super(message); }
}

interface Workspace {
  status: Status;
  projects: Project[];
  refresh: () => void;
  lock: () => void;
  checked: number;
}

export const TeamContext = createContext<Workspace | null>(null);
export function useTeam() {
  const team = useContext(TeamContext);
  if (!team) throw new Error('Project team status has not loaded');
  return team;
}

function lostAccess(error: unknown): boolean {
  return error instanceof RequestError && [401, 403, 404].includes(error.status);
}

/** No shared cache. A changed path immediately hides the previous result. */
export function useRead<T>(path: string | null) {
  const { checked, lock } = useTeam();
  const [result, setResult] = useState<{ path: string; data?: T; error?: string }>();
  const [sequence, setSequence] = useState(0);
  useEffect(() => {
    if (!path) return;
    const controller = new AbortController();
    const { signal } = controller;
    request<T>(path, signal).then(data => {
      if (!signal.aborted) setResult({ path, data });
    }).catch(error => {
      if (signal.aborted) return;
      if (lostAccess(error)) lock();
      else setResult({ path, error: error.message });
    });
    return () => controller.abort();
  }, [path, checked, sequence, lock]);
  return {
    data: result?.path === path ? result.data : undefined,
    error: result?.path === path ? result.error : undefined,
    refresh: () => setSequence(n => n + 1),
  };
}

export function useAction() {
  const { lock, refresh } = useTeam();
  const current = useRef<AbortController | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  useEffect(() => () => current.current?.abort(), []);

  async function run<T>(
    path: string, method: 'POST' | 'DELETE' | 'PATCH', body: object | undefined,
    success: (value: T) => void,
  ) {
    if (current.current) return;
    const controller = new AbortController();
    current.current = controller;
    setBusy(true);
    setError('');
    try {
      const value = await request<T>(path, controller.signal, method, body);
      if (!controller.signal.aborted) success(value);
    } catch (error) {
      if (controller.signal.aborted) return;
      if (path === 'enable' && error instanceof RequestError && error.status === 403) {
        setError('Could not enable project teams. Check your current password and owner access.');
        refresh();
      } else if (lostAccess(error)) lock();
      else setError(error instanceof Error ? error.message : 'Could not save');
    } finally {
      current.current = null;
      if (!controller.signal.aborted) setBusy(false);
    }
  }
  return { busy, error, run };
}
