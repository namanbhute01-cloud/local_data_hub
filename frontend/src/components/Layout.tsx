import React from 'react';
import { Link, useRouter } from '../app/router';
import { useAuth } from '../app/auth';

interface NavItem {
  to: string;
  label: string;
  match: (pathname: string) => boolean;
  icon: React.ReactNode;
}

const icon = (paths: React.ReactNode) => (
  <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
    {paths}
  </svg>
);

const NAV_ITEMS: NavItem[] = [
  {
    to: '/',
    label: 'Overview',
    match: (p) => p === '/',
    icon: icon(
      <>
        <rect x="3" y="3" width="7" height="9" rx="1.5" />
        <rect x="14" y="3" width="7" height="5" rx="1.5" />
        <rect x="14" y="12" width="7" height="9" rx="1.5" />
        <rect x="3" y="16" width="7" height="5" rx="1.5" />
      </>,
    ),
  },
  {
    to: '/assets',
    label: 'Assets',
    match: (p) => p === '/assets' || p.startsWith('/assets/'),
    icon: icon(
      <>
        <rect x="3" y="4" width="18" height="16" rx="2" />
        <circle cx="8.5" cy="9.5" r="1.5" />
        <path d="m21 15-4.5-4.5L7 20" />
      </>,
    ),
  },
  {
    to: '/exports',
    label: 'Exports',
    match: (p) => p === '/exports',
    icon: icon(
      <>
        <path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8z" />
        <path d="M14 3v5h5" />
        <path d="M9 13h6M9 17h4" />
      </>,
    ),
  },
  {
    to: '/sources',
    label: 'Sources',
    match: (p) => p === '/sources',
    icon: icon(
      <>
        <path d="M4 7h16M4 12h16M4 17h10" />
        <circle cx="19" cy="17" r="2" />
      </>,
    ),
  },
  {
    to: '/storage',
    label: 'Storage & jobs',
    match: (p) => p === '/storage',
    icon: icon(
      <>
        <ellipse cx="12" cy="6" rx="8" ry="3" />
        <path d="M4 6v6c0 1.7 3.6 3 8 3s8-1.3 8-3V6" />
        <path d="M4 12v6c0 1.7 3.6 3 8 3s8-1.3 8-3v-6" />
      </>,
    ),
  },
  {
    to: '/health',
    label: 'Health',
    match: (p) => p === '/health',
    icon: icon(
      <>
        <path d="M3 12h4l2.5-6 4 12 2.5-6h5" />
      </>,
    ),
  },
  {
    to: '/audit',
    label: 'Audit',
    match: (p) => p === '/audit',
    icon: icon(
      <>
        <path d="M12 3 4 6v6c0 4.5 3.4 7.8 8 9 4.6-1.2 8-4.5 8-9V6z" />
        <path d="m9 12 2 2 4-4" />
      </>,
    ),
  },
];

export function Layout({ children }: { children: React.ReactNode }) {
  const { pathname } = useRouter();
  const { user, logout } = useAuth();

  return (
    <div className="shell">
      <aside className="sidebar">
        <Link to="/" className="brand" aria-label="Local Data Hub overview">
          <span className="brand-mark" aria-hidden="true">
            <svg viewBox="0 0 40 40" width="34" height="34">
              <rect width="40" height="40" rx="10" fill="#0f172a" />
              <ellipse cx="20" cy="13" rx="10" ry="3.6" fill="#38bdf8" />
              <path d="M10 13v6c0 2 4.5 3.6 10 3.6s10-1.6 10-3.6v-6" fill="none" stroke="#818cf8" strokeWidth="3" />
              <path d="M10 21v6c0 2 4.5 3.6 10 3.6s10-1.6 10-3.6v-6" fill="none" stroke="#34d399" strokeWidth="3" />
            </svg>
          </span>
          <span className="brand-text">
            <strong>Local Data Hub</strong>
            <small>Evidence service</small>
          </span>
        </Link>

        <nav className="nav" aria-label="Primary">
          {NAV_ITEMS.map((item) => {
            const active = item.match(pathname);
            return (
              <Link key={item.to} to={item.to} className={`nav-link ${active ? 'active' : ''}`} aria-current={active ? 'page' : undefined}>
                {item.icon}
                <span>{item.label}</span>
              </Link>
            );
          })}
        </nav>

        <div className="sidebar-foot">
          <a className="nav-link nav-link-subtle" href="/api/docs" target="_blank" rel="noopener noreferrer">
            <svg viewBox="0 0 24 24" width="18" height="18" fill="none" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
              <path d="M4 5a2 2 0 0 1 2-2h12v18H6a2 2 0 0 1-2-2z" />
              <path d="M8 7h6M8 11h6" />
            </svg>
            <span>API docs</span>
          </a>
          <div className="session-box">
            <div className="session-user">
              <span className="avatar" aria-hidden="true">
                {(user?.username ?? '?').slice(0, 1).toUpperCase()}
              </span>
              <div>
                <strong>{user?.username ?? 'owner'}</strong>
                <small>Owner session</small>
              </div>
            </div>
            <button type="button" className="btn btn-small btn-ghost btn-block" onClick={() => void logout()}>
              Sign out
            </button>
          </div>
        </div>
      </aside>
      <main className="content">{children}</main>
    </div>
  );
}

export function PageHeader({
  title,
  subtitle,
  actions,
}: {
  title: string;
  subtitle?: React.ReactNode;
  actions?: React.ReactNode;
}) {
  return (
    <header className="page-head">
      <div>
        <h1>{title}</h1>
        {subtitle ? <p className="page-subtitle">{subtitle}</p> : null}
      </div>
      {actions ? <div className="page-actions">{actions}</div> : null}
    </header>
  );
}
