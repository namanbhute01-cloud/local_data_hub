import { Link } from '../app/router';
import { EmptyState } from '../components/ui';
import { PageHeader } from '../components/Layout';

export function NotFoundPage() {
  return (
    <>
      <PageHeader title="Page not found" />
      <div className="panel">
        <EmptyState
          title="That page does not exist"
          action={
            <Link to="/" className="btn btn-primary">
              Back to overview
            </Link>
          }
        >
          Check the address or use the navigation to find assets, sources and storage tools.
        </EmptyState>
      </div>
    </>
  );
}
