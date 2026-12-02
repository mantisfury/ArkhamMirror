import { FormEvent, useState } from 'react';
import { useAuth } from '../../context/AuthContext';
import { authenticatedFetch } from '../../utils/api';

export function Password({ close }: { close: () => void }) {
  const { logout } = useAuth();
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const form = event.currentTarget;
    const fields = new FormData(form);
    const password = String(fields.get('password'));
    if (Array.from(password).length < 12 || password !== fields.get('confirm')) {
      setError('Enter the same password of at least 12 characters in both fields.');
      return;
    }
    form.reset();
    setBusy(true);
    setError('');
    try {
      const result = await authenticatedFetch('/api/auth/users/me', {
        method: 'PATCH', cache: 'no-store', redirect: 'error',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ password }),
      });
      if (result.ok || result.status === 401) logout();
      else setError('Password change was rejected. Check your password and try again.');
    } catch {
      setError('Could not confirm the change. Check your connection before trying again.');
    } finally {
      setBusy(false);
    }
  }
  return <form className="team-panel team-intro" onSubmit={submit}>
    <h2>Change password</h2>
    <p>Use at least 12 characters. Saving signs you out of all sessions. Save any drafts first.</p>
    <label>New password
      <input name="password" type="password" autoComplete="new-password" required minLength={12} disabled={busy} />
    </label>
    <label>Confirm new password
      <input name="confirm" type="password" autoComplete="new-password" required minLength={12} disabled={busy} />
    </label>
    {error && <p role="alert">{error}</p>}
    <div className="team-actions team-pages">
      <button className="team-primary" disabled={busy}>Save password and sign out</button>
      <button type="button" onClick={close} disabled={busy}>Cancel</button>
    </div>
  </form>;
}
