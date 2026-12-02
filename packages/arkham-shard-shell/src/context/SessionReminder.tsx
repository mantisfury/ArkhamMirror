import { useEffect, useState } from 'react';
import { checkAccess, endSession, recordActivity, remaining } from '../utils/session';

export function SessionReminder({ token }: { token: string }) {
  const [warning, setWarning] = useState<{ seconds: number; idle: boolean }>();

  useEffect(() => {
    let checked = Date.now();
    const tick = () => {
      const time = remaining();
      if (!time) return;
      if (!document.hidden && Date.now() - Math.max(time.last, checked) >= 60000) {
        checked = Date.now();
        void checkAccess(token);
      }
      const seconds = Math.ceil(Math.min(time.idle, time.absolute) / 1000);
      setWarning(seconds <= 120 ? { seconds, idle: time.idle < time.absolute } : undefined);
    };
    tick();
    const timer = window.setInterval(tick, 1000);
    const events = ['keydown', 'pointerdown', 'wheel', 'touchstart'];
    for (const event of events) {
      window.addEventListener(event, recordActivity, { passive: true, capture: true });
    }
    document.addEventListener('visibilitychange', tick);
    return () => {
      clearInterval(timer);
      for (const event of events) window.removeEventListener(event, recordActivity, true);
      document.removeEventListener('visibilitychange', tick);
    };
  }, [token]);

  if (!warning) return null;
  return (
    <aside style={{
      position: 'fixed', zIndex: 100000, bottom: '1rem', right: '1rem',
      width: 'min(22rem, 90vw)', borderRadius: '0.5rem', padding: '1rem',
      color: '#f9fafb', background: '#202d42', border: '2px solid #f9bb49',
      boxShadow: '0 6px 20px #0006',
    }}>
      <strong role="alert">{warning.idle ? 'Idle session' : 'Sign-in expires soon'}</strong>
      <p>Automatic sign-out in {warning.seconds} seconds. Save your work now.</p>
      {warning.idle && (
        <button onClick={event => void recordActivity(event.nativeEvent)}>Keep working</button>
      )}
      <button onClick={() => void endSession(token)}>Sign out now</button>
    </aside>
  );
}
