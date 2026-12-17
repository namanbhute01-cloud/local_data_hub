import { FormEvent, useCallback, useEffect, useMemo, useRef, useState } from 'react';
import { api, describeError } from '../api/client';
import { useRouter } from '../app/router';
import { formatDateTime } from '../app/format';
import { AssetCard } from '../components/AssetCard';
import { PageHeader } from '../components/Layout';
import { EmptyState, ErrorBanner, LoadingPanel, Pagination } from '../components/ui';
import type { AssetFilters, Page, AssetItem, OverviewResponse } from '../types/api';

const LIMIT_OPTIONS = [12, 24, 48];
const SUMMARY_OPTIONS = [
  { value: '', label: 'Any availability' },
  { value: 'LOCAL_ONLY', label: 'Local only' },
  { value: 'LOCAL_AND_REMOTE', label: 'Local + Drive' },
  { value: 'REMOTE_ONLY', label: 'Drive only' },
  { value: 'ATTENTION_REQUIRED', label: 'Attention required' },
];
const LOCAL_STATE_OPTIONS = [
  { value: '', label: 'Any local state' },
  { value: 'READY', label: 'READY' },
  { value: 'MISSING', label: 'MISSING' },
  { value: 'CORRUPT', label: 'CORRUPT' },
];

interface FilterDraft {
  q: string;
  source_app: string;
  asset_type: string;
  tag: string;
  summary: string;
  local_state: string;
  created_from: string;
  created_to: string;
  sort: 'newest' | 'oldest';
  limit: number;
  page: number;
}

function draftFromSearch(search: string): FilterDraft {
  const params = new URLSearchParams(search);
  const limitRaw = Number(params.get('limit'));
  return {
    q: params.get('q') ?? '',
    source_app: params.get('source_app') ?? '',
    asset_type: params.get('asset_type') ?? '',
    tag: params.get('tag') ?? '',
    summary: params.get('summary') ?? '',
    local_state: params.get('local_state') ?? '',
    created_from: params.get('created_from') ?? '',
    created_to: params.get('created_to') ?? '',
    sort: params.get('sort') === 'oldest' ? 'oldest' : 'newest',
    limit: LIMIT_OPTIONS.includes(limitRaw) ? limitRaw : 24,
    page: Math.max(1, Number(params.get('page')) || 1),
  };
}

function searchFromDraft(draft: FilterDraft): string {
  const params = new URLSearchParams();
  if (draft.q.trim()) params.set('q', draft.q.trim());
  if (draft.source_app) params.set('source_app', draft.source_app);
  if (draft.asset_type.trim()) params.set('asset_type', draft.asset_type.trim());
  if (draft.tag.trim()) params.set('tag', draft.tag.trim());
  if (draft.summary) params.set('summary', draft.summary);
  if (draft.local_state) params.set('local_state', draft.local_state);
  if (draft.created_from) params.set('created_from', draft.created_from);
  if (draft.created_to) params.set('created_to', draft.created_to);
  if (draft.sort !== 'newest') params.set('sort', draft.sort);
  if (draft.limit !== 24) params.set('limit', String(draft.limit));
  if (draft.page > 1) params.set('page', String(draft.page));
  const text = params.toString();
  return text ? `?${text}` : '';
}

function apiFiltersFromDraft(draft: FilterDraft): AssetFilters {
  return {
    page: draft.page,
    limit: draft.limit,
    q: draft.q.trim() || undefined,
    source_app: draft.source_app || undefined,
    asset_type: draft.asset_type.trim() || undefined,
    tag: draft.tag.trim() || undefined,
    summary: draft.summary || undefined,
    local_state: draft.local_state || undefined,
    created_from: draft.created_from || undefined,
    created_to: draft.created_to || undefined,
    sort: draft.sort,
  };
}

function activeFilterCount(draft: FilterDraft): number {
  let count = 0;
  if (draft.q.trim()) count += 1;
  if (draft.source_app) count += 1;
  if (draft.asset_type.trim()) count += 1;
  if (draft.tag.trim()) count += 1;
  if (draft.summary) count += 1;
  if (draft.local_state) count += 1;
  if (draft.created_from) count += 1;
  if (draft.created_to) count += 1;
  return count;
}

export function AssetsPage() {
  const { search, navigate } = useRouter();
  const committed = useMemo(() => draftFromSearch(search), [search]);
  const [draft, setDraft] = useState<FilterDraft>(committed);
  const [result, setResult] = useState<Page<AssetItem> | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [sources, setSources] = useState<Array<{ slug: string; display_name: string; enabled: boolean }>>([]);
  const [types, setTypes] = useState<string[]>([]);
  const [reloadTick, setReloadTick] = useState(0);
  const requestSeq = useRef(0);

  // Keep the form draft in sync with browser back/forward navigation.
  useEffect(() => {
    setDraft(committed);
  }, [committed]);

  useEffect(() => {
    let cancelled = false;
    Promise.allSettled([api.listSources(), api.overview()]).then(([sourcesRes, overviewRes]) => {
      if (cancelled) return;
      if (sourcesRes.status === 'fulfilled') {
        setSources(sourcesRes.value.map((s) => ({ slug: s.slug, display_name: s.display_name, enabled: s.enabled })));
      }
      if (overviewRes.status === 'fulfilled') {
        const overview: OverviewResponse = overviewRes.value;
        setTypes(overview.asset_types.map((t) => t.asset_type));
      }
    });
    return () => {
      cancelled = true;
    };
  }, []);

  const load = useCallback(async () => {
    const seq = requestSeq.current + 1;
    requestSeq.current = seq;
    setLoading(true);
    setError(null);
    try {
      const response = await api.listAssets(apiFiltersFromDraft(committed));
      if (requestSeq.current === seq) setResult(response);
    } catch (err) {
      if (requestSeq.current === seq) setError(describeError(err));
    } finally {
      if (requestSeq.current === seq) setLoading(false);
    }
  }, [committed]);

  useEffect(() => {
    void load();
  }, [load, reloadTick]);

  const commit = (next: FilterDraft, replace = true) => {
    navigate(`/assets${searchFromDraft(next)}`, { replace });
  };

  const onSubmit = (event: FormEvent) => {
    event.preventDefault();
    commit({ ...draft, page: 1 });
  };

  const onFilterChange = (patch: Partial<FilterDraft>) => {
    const next = { ...draft, ...patch, page: 1 };
    setDraft(next);
    // Selects and date pickers apply immediately; free-text fields apply on submit.
    commit(next);
  };

  const reset = () => {
    const clean = draftFromSearch('');
    setDraft(clean);
    commit(clean);
  };

  const goToPage = (page: number) => {
    const next = { ...committed, page };
    commit(next, false);
  };

  const activeCount = activeFilterCount(committed);
  const typeOptions = draft.asset_type.trim() && !types.includes(draft.asset_type.trim()) ? [...types, draft.asset_type.trim()] : types;

  return (
    <>
      <PageHeader
        title="Assets"
        subtitle={
          result
            ? `${result.total.toLocaleString()} asset${result.total === 1 ? '' : 's'} · page ${result.page} of ${Math.max(1, result.pages)}`
            : 'Search the local catalogue'
        }
        actions={
          <button type="button" className="btn" onClick={() => setReloadTick((n) => n + 1)} disabled={loading}>
            Refresh
          </button>
        }
      />

      <section className="panel filter-panel">
        <form onSubmit={onSubmit} className="filter-form">
          <div className="field field-grow">
            <span>Search</span>
            <input
              type="search"
              placeholder="Filename, asset ID, source asset ID or source record ID"
              value={draft.q}
              onChange={(e) => setDraft({ ...draft, q: e.target.value })}
              maxLength={200}
            />
          </div>
          <label className="field">
            <span>Source app</span>
            <select value={draft.source_app} onChange={(e) => onFilterChange({ source_app: e.target.value })}>
              <option value="">All sources</option>
              {sources.map((s) => (
                <option key={s.slug} value={s.slug}>
                  {s.display_name} ({s.slug})
                </option>
              ))}
              {draft.source_app && !sources.some((s) => s.slug === draft.source_app) ? (
                <option value={draft.source_app}>{draft.source_app}</option>
              ) : null}
            </select>
          </label>
          <label className="field">
            <span>Asset type</span>
            <input
              list="ldh-asset-types"
              placeholder="Any type"
              value={draft.asset_type}
              onChange={(e) => setDraft({ ...draft, asset_type: e.target.value })}
              maxLength={64}
            />
            <datalist id="ldh-asset-types">
              {typeOptions.map((type) => (
                <option key={type} value={type} />
              ))}
            </datalist>
          </label>
          <label className="field">
            <span>Tag</span>
            <input
              type="text"
              placeholder="e.g. truck"
              value={draft.tag}
              onChange={(e) => setDraft({ ...draft, tag: e.target.value })}
              maxLength={64}
            />
          </label>
          <label className="field">
            <span>Availability</span>
            <select value={draft.summary} onChange={(e) => onFilterChange({ summary: e.target.value })}>
              {SUMMARY_OPTIONS.map((opt) => (
                <option key={opt.value} value={opt.value}>
                  {opt.label}
                </option>
              ))}
            </select>
          </label>
          <label className="field">
            <span>Local state</span>
            <select value={draft.local_state} onChange={(e) => onFilterChange({ local_state: e.target.value })}>
              {LOCAL_STATE_OPTIONS.map((opt) => (
                <option key={opt.value} value={opt.value}>
                  {opt.label}
                </option>
              ))}
            </select>
          </label>
          <label className="field">
            <span>Created from</span>
            <input type="date" value={draft.created_from} onChange={(e) => onFilterChange({ created_from: e.target.value })} />
          </label>
          <label className="field">
            <span>Created to</span>
            <input type="date" value={draft.created_to} onChange={(e) => onFilterChange({ created_to: e.target.value })} />
          </label>
          <label className="field">
            <span>Sort</span>
            <select value={draft.sort} onChange={(e) => onFilterChange({ sort: e.target.value === 'oldest' ? 'oldest' : 'newest' })}>
              <option value="newest">Newest first</option>
              <option value="oldest">Oldest first</option>
            </select>
          </label>
          <label className="field">
            <span>Per page</span>
            <select value={draft.limit} onChange={(e) => onFilterChange({ limit: Number(e.target.value) })}>
              {LIMIT_OPTIONS.map((n) => (
                <option key={n} value={n}>
                  {n}
                </option>
              ))}
            </select>
          </label>
          <div className="filter-actions">
            <button type="submit" className="btn btn-primary">
              Apply search
            </button>
            <button type="button" className="btn btn-ghost" onClick={reset} disabled={activeCount === 0 && draft.sort === 'newest' && draft.limit === 24}>
              Reset filters
            </button>
          </div>
        </form>
      </section>

      {error ? <ErrorBanner message={error} onRetry={() => setReloadTick((n) => n + 1)} /> : null}

      {loading && !result ? <LoadingPanel label="Loading assets…" /> : null}

      {!loading && result && result.items.length === 0 ? (
        <div className="panel">
          <EmptyState
            title={activeCount > 0 ? 'No assets match these filters' : 'No assets ingested yet'}
            action={
              activeCount > 0 ? (
                <button type="button" className="btn" onClick={reset}>
                  Clear filters
                </button>
              ) : undefined
            }
          >
            {activeCount > 0
              ? 'Adjust the search or filters to widen the result set.'
              : 'Register a source application, issue an API key, and submit manifests through the ingestion API.'}
          </EmptyState>
        </div>
      ) : null}

      {result && result.items.length > 0 ? (
        <>
          <div className={`asset-grid ${loading ? 'is-loading' : ''}`}>
            {result.items.map((asset) => (
              <AssetCard key={asset.asset_id} asset={asset} />
            ))}
          </div>
          <div className="list-foot">
            <span className="muted small">
              {activeCount > 0 ? `${activeCount} active filter${activeCount === 1 ? '' : 's'} · ` : ''}
              Last loaded {formatDateTime(new Date().toISOString())}
            </span>
            <Pagination page={result.page} pages={result.pages} total={result.total} onChange={goToPage} />
          </div>
        </>
      ) : null}
    </>
  );
}
