import { useState, type FormEvent } from 'react';
import { authenticatedFetch } from '../../utils/api';
import { activeToken, endSession } from '../../utils/session';

export function ChangePassword({ onCancel }: { onCancel?: () => void }) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    const token = activeToken();
    if (busy || !token) return;
    const form = event.currentTarget;
    const fields = new FormData(form);
    const password = String(fields.get('password'));
    if (Array.from(password).length < 12 || fields.get('confirm') !== password) {
      setError('Enter the same new password of at least 12 characters in both fields.');
      return;
    }
    setBusy(true);
    setError('');
    form.reset();
    try {
      const result = await authenticatedFetch('/api/auth/users/me', {
        method: 'PATCH', headers: { 'Content-Type': 'application/json' },
        redirect: 'error', body: JSON.stringify({ current_password: fields.get('current'), password }),
      });
      if (result.ok) {
        void endSession(token, 'Password updated. Sign in again with your new password.', true);
      } else if (result.status === 403) {
        setError('Check your current password.');
      } else if (result.status === 429) {
        setError('Too many requests. Wait one minute and try again.');
      } else {
        setError('The password change was rejected.');
      }
    } catch {
      setError('Could not confirm your change. Check the local server.');
    } finally {
      setBusy(false);
    }
  }

  return (
    <form className="local-password" onSubmit={submit}>
      <p>Use at least 12 characters. Save your work first. This ends all sign-ins for your account.</p>
      <label>Current password
        <input type="password" name="current" autoComplete="current-password" required />
      </label>
      <label>New password
        <input type="password" name="password" autoComplete="new-password" minLength={12} required />
      </label>
      <label>Confirm new password
        <input type="password" name="confirm" autoComplete="new-password" minLength={12} required />
      </label>
      {error && <p role="alert">{error}</p>}
      <button type="submit" disabled={busy}>Save password and sign out</button>
      {onCancel && <button type="button" disabled={busy} onClick={onCancel}>Cancel</button>}
    </form>
  );
}
