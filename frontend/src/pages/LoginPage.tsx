import { FormEvent, useEffect, useState } from 'react';
import { api, describeError } from '../api/client';
import { useAuth } from '../app/auth';
import { useRouter } from '../app/router';
import { ErrorBanner, Notice, Spinner } from '../components/ui';

export function LoginPage() {
  const { login } = useAuth();
  const { navigate } = useRouter();
  const [username, setUsername] = useState('');
  const [password, setPassword] = useState('');
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [bootstrapRequired, setBootstrapRequired] = useState<boolean | null>(null);

  useEffect(() => {
    let cancelled = false;
    api
      .bootstrapStatus()
      .then((status) => {
        if (!cancelled) setBootstrapRequired(status.bootstrap_required);
      })
      .catch(() => {
        if (!cancelled) setBootstrapRequired(null);
      });
    return () => {
      cancelled = true;
    };
  }, []);

  const onSubmit = async (event: FormEvent) => {
    event.preventDefault();
    if (busy) return;
    setError(null);
    setBusy(true);
    try {
      await login(username.trim(), password);
      navigate('/', { replace: true });
    } catch (err) {
      setError(describeError(err));
      setPassword('');
    } finally {
      setBusy(false);
    }
  };

  return (
    <div className="login-screen">
      <div className="login-panel">
        <div className="login-brand">
          <span className="brand-mark" aria-hidden="true">
            <svg viewBox="0 0 40 40" width="44" height="44">
              <rect width="40" height="40" rx="10" fill="#0f172a" />
              <ellipse cx="20" cy="13" rx="10" ry="3.6" fill="#38bdf8" />
              <path d="M10 13v6c0 2 4.5 3.6 10 3.6s10-1.6 10-3.6v-6" fill="none" stroke="#818cf8" strokeWidth="3" />
              <path d="M10 21v6c0 2 4.5 3.6 10 3.6s10-1.6 10-3.6v-6" fill="none" stroke="#34d399" strokeWidth="3" />
            </svg>
          </span>
          <div>
            <h1>Local Data Hub</h1>
            <p className="muted">Private owner sign-in for this evidence service.</p>
          </div>
        </div>

        {bootstrapRequired ? (
          <Notice tone="info" title="No owner account exists yet.">
            Run <code>ldh create-owner --username owner --password-stdin</code> on the host to create the first owner before signing in.
          </Notice>
        ) : null}

        {error ? <ErrorBanner message={error} /> : null}

        <form className="form-stack" onSubmit={onSubmit} autoComplete="on">
          <label className="field">
            <span>Username</span>
            <input
              type="text"
              name="username"
              autoComplete="username"
              value={username}
              onChange={(e) => setUsername(e.target.value)}
              required
              autoFocus
              maxLength={64}
            />
          </label>
          <label className="field">
            <span>Password</span>
            <input
              type="password"
              name="password"
              autoComplete="current-password"
              value={password}
              onChange={(e) => setPassword(e.target.value)}
              required
              maxLength={256}
            />
          </label>
          <button type="submit" className="btn btn-primary btn-block" disabled={busy}>
            {busy ? <Spinner label="Signing in…" /> : 'Sign in'}
          </button>
        </form>

        <p className="login-foot muted">
          Sessions use an HttpOnly cookie and CSRF-protected requests. Authentication stays enabled on loopback, LAN and
          Tailscale access.
        </p>
      </div>
    </div>
  );
}
