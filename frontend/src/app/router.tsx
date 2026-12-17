import React, { createContext, useContext, useEffect, useMemo, useState } from 'react';

interface LocationState {
  pathname: string;
  search: string;
  hash: string;
}

interface RouterValue extends LocationState {
  navigate: (to: string, options?: { replace?: boolean }) => void;
}

const RouterContext = createContext<RouterValue | null>(null);

function readLocation(): LocationState {
  return { pathname: window.location.pathname, search: window.location.search, hash: window.location.hash };
}

function normalizePath(to: string): string {
  if (!to.startsWith('/')) return `/${to}`;
  return to;
}

export function RouterProvider({ children }: { children: React.ReactNode }) {
  const [location, setLocation] = useState<LocationState>(readLocation);

  useEffect(() => {
    const onPop = () => setLocation(readLocation());
    window.addEventListener('popstate', onPop);
    return () => window.removeEventListener('popstate', onPop);
  }, []);

  const value = useMemo<RouterValue>(
    () => ({
      ...location,
      navigate(to: string, options?: { replace?: boolean }) {
        const target = normalizePath(to);
        if (options?.replace) {
          window.history.replaceState(null, '', target);
        } else {
          window.history.pushState(null, '', target);
        }
        setLocation(readLocation());
        if (!options?.replace) {
          window.scrollTo(0, 0);
        }
      },
    }),
    [location],
  );

  return <RouterContext.Provider value={value}>{children}</RouterContext.Provider>;
}

export function useRouter(): RouterValue {
  const value = useContext(RouterContext);
  if (!value) throw new Error('useRouter must be used inside RouterProvider');
  return value;
}

interface LinkProps extends Omit<React.AnchorHTMLAttributes<HTMLAnchorElement>, 'href'> {
  to: string;
  replace?: boolean;
}

export function Link({ to, replace, onClick, children, ...rest }: LinkProps) {
  const { navigate } = useRouter();
  return (
    <a
      href={to}
      onClick={(event) => {
        onClick?.(event);
        if (event.defaultPrevented) return;
        if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
        if (rest.target && rest.target !== '_self') return;
        event.preventDefault();
        navigate(to, { replace });
      }}
      {...rest}
    >
      {children}
    </a>
  );
}

export interface ParsedRoute {
  name: 'overview' | 'assets' | 'asset-detail' | 'sources' | 'storage' | 'exports' | 'health' | 'audit' | 'login' | 'not-found';
  assetId?: string;
}

export function matchRoute(pathname: string): ParsedRoute {
  const clean = pathname.replace(/\/+$/, '') || '/';
  if (clean === '/') return { name: 'overview' };
  if (clean === '/login') return { name: 'login' };
  if (clean === '/assets') return { name: 'assets' };
  const assetMatch = /^\/assets\/([^/]+)$/.exec(clean);
  if (assetMatch) return { name: 'asset-detail', assetId: decodeURIComponent(assetMatch[1]) };
  if (clean === '/sources') return { name: 'sources' };
  if (clean === '/storage') return { name: 'storage' };
  if (clean === '/exports') return { name: 'exports' };
  if (clean === '/health') return { name: 'health' };
  if (clean === '/audit') return { name: 'audit' };
  return { name: 'not-found' };
}
