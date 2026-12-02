import { FormEvent, ReactNode, useCallback, useEffect, useState } from 'react';
import { Link, Navigate, useLocation } from 'react-router-dom';
import { useAuth } from '../../context/AuthContext';
import { Project, request, RequestError, Status, TeamContext, useAction, useTeam } from './api';
import { Access } from './Access';
import { Casework } from './Casework';
import { ChangePassword } from '../../components/auth/ChangePassword';
import './team.css';

interface Snapshot {
  status: Status;
  projects: Project[];
  checked: number;
}

/** Decide which workspace to mount before starting the legacy shell's providers. */
export function TeamGate({ children }: { children: ReactNode }) {
  const { logout } = useAuth();
  const teamPage = useLocation().pathname === '/team';
  const [snapshot, setSnapshot] = useState<Snapshot>();
  const [error, setError] = useState('');
  const [hidden, setHidden] = useState(document.hidden);
  const [sequence, setSequence] = useState(0);
  const refresh = useCallback(() => setSequence(n => n + 1), []);
  const lock = useCallback(() => {
    setSnapshot(undefined);
    setError('Access changed or the requested item is unavailable. Check access again to continue.');
  }, []);

  useEffect(() => {
    let controller: AbortController | undefined;
    let timer: ReturnType<typeof setTimeout>;
    const cancel = () => {
      clearTimeout(timer);
      controller?.abort();
    };
    const check = async () => {
      cancel();
      if (document.hidden) {
        setHidden(true);
        return;
      }
      const current = new AbortController();
      controller = current;
      const { signal } = current;
      timer = setTimeout(() => {
        current.abort();
        setSnapshot(undefined);
        setError('Access check timed out.');
      }, 15000);
      try {
        const status = await request<Status>('status', signal);
        let projects: Project[] = [];
        if (status.enabled && status.eligible && teamPage) {
          projects = (await request<{ items: Project[] }>('projects', signal)).items;
        }
        if (signal.aborted) return;
        setError('');
        setSnapshot({ status, projects, checked: Date.now() });
        setHidden(false);
        clearTimeout(timer);
        if (teamPage || !status.owner) timer = setTimeout(check, 20000);
      } catch (error) {
        if (signal.aborted) return;
        clearTimeout(timer);
        if (error instanceof RequestError && error.status === 401) {
          logout();
          return;
        }
        setSnapshot(undefined);
        setError('Could not verify access. Check your connection or sign in again.');
      }
    };
    const suspend = () => { cancel(); setHidden(true); };
    const resume = (event: PageTransitionEvent) => { if (event.persisted) void check(); };
    void check();
    document.addEventListener('visibilitychange', check);
    window.addEventListener('pagehide', suspend);
    window.addEventListener('pageshow', resume);
    return () => {
      cancel();
      document.removeEventListener('visibilitychange', check);
      window.removeEventListener('pagehide', suspend);
      window.removeEventListener('pageshow', resume);
    };
  }, [sequence, teamPage]);

  if (!snapshot) {
    return <main className="team team-start">
      <h1>ArkhamMirror</h1>
      <p role="status">{error || 'Checking workspace access…'}</p>
      {error && <div className="team-actions">
        <button onClick={refresh}>Check access again</button>
        <button onClick={logout}>Sign out</button>
      </div>}
    </main>;
  }
  const { status } = snapshot;
  if (status.enabled && (!status.owner || !status.eligible) && !teamPage) return <Navigate to="/team" replace />;
  if (teamPage && !status.enabled && !status.can_enable) return <Navigate to="/" replace />;
  const restricted = teamPage || !status.owner;
  return <TeamContext.Provider value={{ ...snapshot, refresh, lock }}>
    {restricted && hidden && <p role="status">Checking workspace access…</p>}
    <div style={{ display: restricted && hidden ? 'none' : 'contents' }}>
      {teamPage ? <Workspace key={status.role} /> : children}
    </div>
  </TeamContext.Provider>;
}

function Workspace() {
  const { user, logout } = useAuth();
  const { status, refresh } = useTeam();
  const [manage, setManage] = useState(false);
  const [changePassword, setChangePassword] = useState(false);
  return <div className="team">
    <header className="team-header">
      <strong>ArkhamMirror <span> / Project teams</span></strong>
      <div className="team-actions">
        {status.owner && status.eligible && <Link to="/projects">Owner workspace</Link>}
        <span>{user?.email} · {status.owner ? 'Installation owner' : status.role}</span>
        {status.enabled && <button onClick={() => setChangePassword(true)}>Change password</button>}
        <button onClick={logout}>Sign out</button>
      </div>
    </header>
    <main className="team-main">
      {changePassword && <section className="team-panel team-intro">
        <h2>Change password</h2>
        <ChangePassword onCancel={() => setChangePassword(false)} />
      </section>}
      {!status.eligible ? <p role="alert">Project teams require a single organization. Ask the installation owner for help.</p>
        : !status.enabled ? <Enable />
        : <>
          <nav className="team-actions team-nav" aria-label="Project teams">
            <button aria-pressed={!manage} onClick={() => setManage(false)}>Casework</button>
            {status.role !== 'viewer' && <button aria-pressed={manage} onClick={() => setManage(true)}>Manage access</button>}
            <button onClick={refresh}>Refresh access</button>
          </nav>
          {manage && status.role !== 'viewer' ? <Access /> : <Casework />}
        </>}
    </main>
  </div>;
}

function Enable() {
  const { refresh } = useTeam();
  const [confirm, setConfirm] = useState(false);
  const action = useAction();
  function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!confirm || action.busy) return;
    const form = event.currentTarget;
    const currentPassword = new FormData(form).get('current');
    form.reset();
    setConfirm(false);
    void action.run('enable', 'POST', { confirm: true, current_password: currentPassword }, refresh);
  }
  return <form className="team-panel team-intro" onSubmit={submit}>
    <h1>Enable project teams</h1>
    <p>Project teams are off. This optional pilot is for trusted accounts on this computer only. Enabling it permanently changes access for other accounts.</p>
    <ul>
      <li>You keep the owner workspace and manage projects and user accounts there.</li>
      <li>Other accounts must sign in again and lose access to organization-wide Templates, Letters, Reports and Packets. The underlying records remain.</li>
      <li>Other administrators can see all active projects and assign analysts. Analysts can share their assigned projects with the viewers they supervise. Viewers can read and search, with no upload or edit permissions. Existing project member labels do not grant access.</li>
      <li>There is no switch back to organization-wide sharing. Back up the database, files and configuration first.</li>
    </ul>
    <p>Review the administrator accounts and project contents before sharing. Each person should sign out before switching accounts. Enabling teams does not change network settings. Remote access remains unsafe and unsupported.</p>
    <label>Current password
      <input type="password" name="current" autoComplete="current-password" required disabled={action.busy} />
    </label>
    <label className="team-check">
      <input type="checkbox" disabled={action.busy} checked={confirm} onChange={e => setConfirm(e.target.checked)} />
      I understand that enabling project teams is permanent.
    </label>
    {action.error && <p role="alert">{action.error}</p>}
    <button type="submit" className="team-primary" disabled={!confirm || action.busy}>
      Enable project teams
    </button>
  </form>;
}
