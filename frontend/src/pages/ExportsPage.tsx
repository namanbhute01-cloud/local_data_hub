import { FormEvent, useCallback, useEffect, useMemo, useState } from 'react';
import { api, describeError } from '../api/client';
import { Link, useRouter } from '../app/router';
import { formatBytes, formatDateTime, isCsvAsset } from '../app/format';
import { ContentPreview } from '../components/ContentPreview';
import { PageHeader } from '../components/Layout';
import { EmptyState, ErrorBanner, LoadingPanel, Modal, Notice, Pagination } from '../components/ui';
import type { AssetItem, Page } from '../types/api';

const KINDS: Array<{ value: 'exports' | 'csv' | 'json'; label: string }> = [
  { value: 'exports', label: 'All exports' },
  { value: 'csv', label: 'CSV snapshots' },
  { value: 'json', label: 'JSON artifacts' },
];

interface ExportsUrlState {
  kind: 'exports' | 'csv' | 'json';
  q: string;
  source_app: string;
  page: number;
}

function parseExportSearch(search: string): ExportsUrlState {
  const params = new URLSearchParams(search);
  const kindRaw = params.get('kind');
  return {
    kind: kindRaw === 'csv' || kindRaw === 'json' ? kindRaw : 'exports',
    q: params.get('q') ?? '',
    source_app: params.get('source_app') ?? '',
    page: Math.max(1, Number(params.get('page')) || 1),
  };
}

function exportSearchString(state: ExportsUrlState): string {
  const params = new URLSearchParams();
  if (state.kind !== 'exports') params.set('kind', state.kind);
  if (state.q.trim()) params.set('q', state.q.trim());
  if (state.source_app) params.set('source_app', state.source_app);
  if (state.page > 1) params.set('page', String(state.page));
  const text = params.toString();
  return text ? `?${text}` : '';
}

function formatLabel(asset: AssetItem): string {
  if (isCsvAsset(asset)) return 'CSV';
  const base = asset.mime_type.split(';')[0].trim().toLowerCase();
  if (base.includes('json')) return 'JSON';
  return asset.mime_type;
}

export function ExportsPage() {
  const { search, navigate } = useRouter();
  const committed = useMemo(() => parseExportSearch(search), [search]);
  const [queryDraft, setQueryDraft] = useState(committed.q);
  const [result, setResult] = useState<Page<AssetItem> | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [sources, setSources] = useState<Array<{ slug: string; display_name: string }>>([]);
  const [preview, setPreview] = useState<AssetItem | null>(null);
  const [reloadTick, setReloadTick] = useState(0);

  useEffect(() => {
    setQueryDraft(committed.q);
  }, [committed.q]);

  useEffect(() => {
    let cancelled = false;
    api
      .listSources()
      .then((items) => {
        if (!cancelled) setSources(items.map((s) => ({ slug: s.slug, display_name: s.display_name })));
      })
      .catch(() => undefined);
    return () => {
      cancelled = true;
    };
  }, []);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const response = await api.listAssets({
        mime_family: committed.kind,
        q: committed.q.trim() || undefined,
        source_app: committed.source_app || undefined,
        page: committed.page,
        limit: 20,
        sort: 'newest',
      });
      setResult(response);
    } catch (err) {
      setError(describeError(err));
    } finally {
      setLoading(false);
    }
  }, [committed]);

  useEffect(() => {
    void load();
  }, [load, reloadTick]);

  const updateUrl = (next: ExportsUrlState, replace = true) => {
    navigate(`/exports${exportSearchString(next)}`, { replace });
  };

  const onSubmit = (event: FormEvent) => {
    event.preventDefault();
    updateUrl({ ...committed, q: queryDraft, page: 1 });
  };

  const setKind = (kind: ExportsUrlState['kind']) => {
    updateUrl({ ...committed, kind, page: 1 });
  };

  const setSource = (source_app: string) => {
    updateUrl({ ...committed, source_app, page: 1 });
  };

  const resetFilters = () => {
    setQueryDraft('');
    updateUrl({ kind: committed.kind, q: '', source_app: '', page: 1 });
  };

  const hasFilters = Boolean(committed.q.trim() || committed.source_app);

  return (
    <>
      <PageHeader
        title="Exports"
        subtitle="Browse stored CSV snapshots and JSON artifacts. Downloads are served from the hub's authenticated catalogue."
        actions={
          <button type="button" className="btn" onClick={() => setReloadTick((n) => n + 1)} disabled={loading}>
            Refresh
          </button>
        }
      />

      <Notice tone="info" title="Stored artifacts are snapshots.">
        A CSV or JSON file listed here was produced by a source application and stored unchanged at ingestion time. It is not a live query of any
        producer database. For live detection records, use the source application's own read-only interface.
      </Notice>

      <section className="panel filter-panel">
        <div className="tabs" role="tablist" aria-label="Export formats">
          {KINDS.map((kind) => (
            <button
              key={kind.value}
              type="button"
              role="tab"
              aria-selected={committed.kind === kind.value}
              className={`tab ${committed.kind === kind.value ? 'active' : ''}`}
              onClick={() => setKind(kind.value)}
            >
              {kind.label}
            </button>
          ))}
        </div>
        <form className="filter-form" onSubmit={onSubmit}>
          <div className="field field-grow">
            <span>Search exports</span>
            <input
              type="search"
              placeholder="Filename, asset ID or source asset ID"
              value={queryDraft}
              onChange={(e) => setQueryDraft(e.target.value)}
              maxLength={200}
            />
          </div>
          <label className="field">
            <span>Source app</span>
            <select value={committed.source_app} onChange={(e) => setSource(e.target.value)}>
              <option value="">All sources</option>
              {sources.map((s) => (
                <option key={s.slug} value={s.slug}>
                  {s.display_name} ({s.slug})
                </option>
              ))}
              {committed.source_app && !sources.some((s) => s.slug === committed.source_app) ? (
                <option value={committed.source_app}>{committed.source_app}</option>
              ) : null}
            </select>
          </label>
          <div className="filter-actions">
            <button type="submit" className="btn btn-primary">
              Search
            </button>
            <button type="button" className="btn btn-ghost" onClick={resetFilters} disabled={!hasFilters}>
              Clear
            </button>
          </div>
        </form>
      </section>

      {error ? <ErrorBanner message={error} onRetry={() => setReloadTick((n) => n + 1)} /> : null}
      {loading && !result ? <LoadingPanel label="Loading exports…" /> : null}

      {result && result.items.length === 0 && !loading ? (
        <div className="panel">
          <EmptyState
            title={hasFilters ? 'No export artifacts match these filters' : 'No export artifacts stored yet'}
            action={
              hasFilters ? (
                <button type="button" className="btn" onClick={resetFilters}>
                  Clear filters
                </button>
              ) : undefined
            }
          >
            {hasFilters
              ? 'Try another format tab, source app or search term.'
              : 'CSV snapshots and JSON artifacts appear here once a producer ingests them with a CSV or JSON MIME type.'}
          </EmptyState>
        </div>
      ) : null}

      {result && result.items.length > 0 ? (
        <section className="panel">
          <div className="panel-head">
            <h2>
              {result.total.toLocaleString()} artifact{result.total === 1 ? '' : 's'}
            </h2>
            <span className="muted small">Page {result.page} of {Math.max(1, result.pages)}</span>
          </div>
          <div className="table-scroll">
            <table className="data-table">
              <thead>
                <tr>
                  <th>File</th>
                  <th>Format</th>
                  <th>Source</th>
                  <th>Asset type</th>
                  <th className="num">Size</th>
                  <th>Stored</th>
                  <th />
                </tr>
              </thead>
              <tbody>
                {result.items.map((asset) => (
                  <tr key={asset.asset_id}>
                    <td>
                      <Link to={`/assets/${asset.asset_id}`}>{asset.filename}</Link>
                      <div className="mono muted small">{asset.source_asset_id}</div>
                    </td>
                    <td>
                      <span className="chip mono">{formatLabel(asset)}</span>
                    </td>
                    <td>
                      <span className="chip chip-source">{asset.source_app}</span>
                    </td>
                    <td className="mono small">{asset.asset_type}</td>
                    <td className="num">{formatBytes(asset.size_bytes)}</td>
                    <td>{formatDateTime(asset.created_at)}</td>
                    <td className="cell-actions">
                      <button type="button" className="btn btn-small" onClick={() => setPreview(asset)}>
                        Preview
                      </button>
                      <a className="btn btn-small btn-ghost" href={asset.urls.download}>
                        Download
                      </a>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
          <Pagination
            page={result.page}
            pages={result.pages}
            total={result.total}
            onChange={(page) => updateUrl({ ...committed, page }, false)}
          />
        </section>
      ) : null}

      {preview ? (
        <Modal
          title={preview.filename}
          wide
          onClose={() => setPreview(null)}
          footer={
            <>
              <Link to={`/assets/${preview.asset_id}`} className="btn btn-ghost">
                Open asset detail
              </Link>
              <a className="btn btn-primary" href={preview.urls.download}>
                Download
              </a>
              <button type="button" className="btn" onClick={() => setPreview(null)}>
                Close
              </button>
            </>
          }
        >
          <div className="muted small modal-sub">
            Snapshot stored {formatDateTime(preview.created_at)} · source <span className="mono">{preview.source_app}</span> · {formatBytes(preview.size_bytes)}
          </div>
          <ContentPreview asset={preview} />
        </Modal>
      ) : null}
    </>
  );
}
