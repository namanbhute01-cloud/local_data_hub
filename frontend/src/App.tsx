import { useEffect } from 'react';
import { AuthProvider, useAuth } from './app/auth';
import { RouterProvider, matchRoute, useRouter } from './app/router';
import { Layout } from './components/Layout';
import { Spinner } from './components/ui';
import { AssetDetailPage } from './pages/AssetDetailPage';
import { AssetsPage } from './pages/AssetsPage';
import { AuditPage } from './pages/AuditPage';
import { ExportsPage } from './pages/ExportsPage';
import { HealthPage } from './pages/HealthPage';
import { LoginPage } from './pages/LoginPage';
import { NotFoundPage } from './pages/NotFoundPage';
import { OverviewPage } from './pages/OverviewPage';
import { SourcesPage } from './pages/SourcesPage';
import { StoragePage } from './pages/StoragePage';

const ROUTE_TITLES: Record<string, string> = {
  overview: 'Overview',
  assets: 'Assets',
  'asset-detail': 'Asset detail',
  exports: 'Exports',
  sources: 'Sources',
  storage: 'Storage & jobs',
  health: 'Health',
  audit: 'Audit',
  'not-found': 'Not found',
  login: 'Sign in',
};

function AppRoutes() {
  const { pathname, navigate } = useRouter();
  const { status } = useAuth();
  const route = matchRoute(pathname);

  useEffect(() => {
    document.title = `${ROUTE_TITLES[route.name] ?? 'Local Data Hub'} · Local Data Hub`;
  }, [route.name]);

  useEffect(() => {
    if (status === 'authenticated' && route.name === 'login') {
      navigate('/', { replace: true });
    }
  }, [status, route.name, navigate]);

  if (status === 'loading') {
    return (
      <div className="boot-screen">
        <Spinner label="Checking owner session…" />
      </div>
    );
  }

  if (status === 'anonymous') {
    return <LoginPage />;
  }

  if (route.name === 'login') {
    return null;
  }

  let page: React.ReactNode;
  switch (route.name) {
    case 'overview':
      page = <OverviewPage />;
      break;
    case 'assets':
      page = <AssetsPage />;
      break;
    case 'asset-detail':
      page = <AssetDetailPage assetId={route.assetId ?? ''} />;
      break;
    case 'exports':
      page = <ExportsPage />;
      break;
    case 'sources':
      page = <SourcesPage />;
      break;
    case 'storage':
      page = <StoragePage />;
      break;
    case 'health':
      page = <HealthPage />;
      break;
    case 'audit':
      page = <AuditPage />;
      break;
    default:
      page = <NotFoundPage />;
  }

  return <Layout>{page}</Layout>;
}

export default function App() {
  return (
    <RouterProvider>
      <AuthProvider>
        <AppRoutes />
      </AuthProvider>
    </RouterProvider>
  );
}
