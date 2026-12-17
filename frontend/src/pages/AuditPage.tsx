import { FormEvent, useCallback, useEffect, useState } from 'react';
import { api, describeError } from '../api/client';
import { Link } from '../app/router';
import { formatDateTime, shortId } from '../app/format';
import { PageHeader } from '../components/Layout';
import { Badge, EmptyState, ErrorBanner, LoadingPanel, Spinner } from '../components/ui';
import type { AuditEvent } from '../types/api';

const PAGE_SIZE = 50;
const COMMON_EVENTS = [
  'auth.login_success',
  'auth.login_failed',
  'auth.logout',
  'ingestion.created',
  'ingestion.finalized',
  'ingestion.idempotency_conflict',
  'ingestion.failed',
  'ingestion.expired',
  'asset.verified',
  'asset.content_accessed',
  'asset.downloaded',
  'asset.remote_verified',
  'asset.remote_failed',
  'asset.replication_requested',
  'source.created',
  'source.key_created',
  'source.key_revoked',
  'source.enabled',
  'source.disabled',
  'job.retried',
  'backup.created',
  'backup.restored',
  'maintenance.integrity_scan',
];

function eventTone(eventType: string): 'ok' | 'warn' | 'danger' | 'info' | 'neutral' {
  if (eventType.includes('failed') || eventType.includes('conflict') || eventType.includes('corrupt') || eventType.includes('missing')) return 'danger';
  if (eventType.includes('revoked') || eventType.includes('disabled') || eventType.includes('expired')) return 'warn';
  if (eventType.endsWith('.verified') || eventType.endsWith('.finalized') || eventType === 'auth.login_success') return 'ok';
  if (eventType.startsWith('asset.') || eventType.startsWith('ingestion.')) return 'info';
  return 'neutral';
}

export function AuditPage() {
  const [eventDraft, setEventDraft] = useState('');
  const [assetDraft, setAssetDraft] = useState('');
  const [appliedEvent, setAppliedEvent] = useState('');
  const [appliedAsset, setAppliedAsset] = useState('');
  const [events, setEvents] = useState<AuditEvent[] | null>(null);
  const [nextBeforeId, setNextBeforeId] = useState<number | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadingMore, setLoadingMore] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [expanded, setExpanded] = useState<Set<number>>(new Set());
  const [reloadTick, setReloadTick] = useState(0);

  const loadFirst = useCallback(async (eventType: string, assetId: string) => {
    setLoading(true);
    setError(null);
    try {
      const response = await api.listAudit({
        limit: PAGE_SIZE,
        event_type: eventType || undefined,
        asset_id: assetId || undefined,
      });
      setEvents(response.items);
      setNextBeforeId(response.next_before_id);
    } catch (err) {
      setError(describeError(err));
      setEvents(null);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void loadFirst(appliedEvent, appliedAsset);
  }, [loadFirst, appliedEvent, appliedAsset, reloadTick]);

  const applyFilters = (event: FormEvent) => {
    event.preventDefault();
    setAppliedEvent(eventDraft.trim());
    setAppliedAsset(assetDraft.trim());
    setExpanded(new Set());
  };

  const resetFilters = () => {
    setEventDraft('');
    setAssetDraft('');
    setAppliedEvent('');
    setAppliedAsset('');
    setExpanded(new Set());
  };

  const loadMore = async () => {
    if (nextBeforeId === null || loadingMore) return;
    setLoadingMore(true);
    setError(null);
    try {
      const response = await api.listAudit({
        limit: PAGE_SIZE,
        before_id: nextBeforeId,
        event_type: appliedEvent || undefined,
        asset_id: appliedAsset || undefined,
      });
      setEvents((previous) => [...(previous ?? []), ...response.items]);
      setNextBeforeId(response.next_before_id);
    } catch (err) {
      setError(describeError(err));
    } finally {
      setLoadingMore(false);
    }
  };

  const toggle = (id: number) => {
    setExpanded((prev) => {
      const next = new Set(prev);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });
  };

  const hasFilters = Boolean(appliedEvent || appliedAsset);

  return (
    <>
      <PageHeader
        title="Audit trail"
        subtitle="Security-relevant and administrative actions recorded by the hub. Secrets, passwords, raw API keys and tokens are never written here."
        actions={
          <button type="button" className="btn" onClick={() => setReloadTick((n) => n + 1)} disabled={loading}>
            Refresh
          </button>
        }
      />

      <section className="panel filter-panel">
        <form className="filter-form" onSubmit={applyFilters}>
          <label className="field field-grow">
            <span>Event type</span>
            <input
              type="text"
              list="ldh-audit-events"
              placeholder="e.g. ingestion.finalized or auth.login_failed"
              value={eventDraft}
              onChange={(e) => setEventDraft(e.target.value)}
              maxLength={64}
            />
            <datalist id="ldh-audit-events">
              {COMMON_EVENTS.map((name) => (
                <option key={name} value={name} />
              ))}
            </datalist>
          </label>
          <label className="field field-grow">
            <span>Asset ID</span>
            <input
              type="text"
              placeholder="ldh_…"
              value={assetDraft}
              onChange={(e) => setAssetDraft(e.target.value)}
              maxLength={64}
              className="mono"
            />
          </label>
          <div className="filter-actions">
            <button type="submit" className="btn btn-primary">
              Apply filters
            </button>
            <button type="button" className="btn btn-ghost" onClick={resetFilters} disabled={!hasFilters && !eventDraft && !assetDraft}>
              Clear
            </button>
          </div>
        </form>
      </section>

      {error ? <ErrorBanner message={error} onRetry={() => (events ? void loadMore() : setReloadTick((n) => n + 1))} /> : null}
      {loading && !events ? <LoadingPanel label="Loading audit events…" /> : null}

      {events && events.length === 0 && !loading ? (
        <div className="panel">
          <EmptyState
            title={hasFilters ? 'No matching audit events' : 'No audit events yet'}
            action={
              hasFilters ? (
                <button type="button" className="btn" onClick={resetFilters}>
                  Clear filters
                </button>
              ) : undefined
            }
          >
            {hasFilters ? 'Try a different event type or asset ID.' : 'Logins, ingestion events, key changes, downloads and worker actions are appended here as they occur.'}
          </EmptyState>
        </div>
      ) : null}

      {events && events.length > 0 ? (
        <section className="panel">
          <div className="panel-head">
            <h2>{events.length} event{events.length === 1 ? '' : 's'} shown</h2>
            <span className="muted small">{nextBeforeId === null ? 'End of matching history' : 'More history available'}</span>
          </div>
          <div className="table-scroll">
            <table className="data-table audit-table">
              <thead>
                <tr>
                  <th className="num">#</th>
                  <th>When</th>
                  <th>Event</th>
                  <th>Actor</th>
                  <th>Asset</th>
                  <th>Source app</th>
                  <th>Client IP</th>
                  <th>Details</th>
                </tr>
              </thead>
              <tbody>
                {events.map((event) => {
                  const isOpen = expanded.has(event.id);
                  const detailKeys = Object.keys(event.details ?? {});
                  return (
                    <tr key={event.id} className={isOpen ? 'row-expanded' : ''}>
                      <td className="num muted">{event.id}</td>
                      <td title={event.occurred_at}>{formatDateTime(event.occurred_at)}</td>
                      <td>
                        <Badge tone={eventTone(event.event_type)}>{event.event_type}</Badge>
                      </td>
                      <td>
                        <span className="small">{event.actor_type}</span>
                        {event.actor_id ? <div className="mono muted small">{event.actor_id}</div> : null}
                      </td>
                      <td>
                        {event.asset_id ? (
                          <Link to={`/assets/${event.asset_id}`} className="mono small" title={event.asset_id}>
                            {shortId(event.asset_id, 16)}
                          </Link>
                        ) : (
                          <span className="muted">—</span>
                        )}
                      </td>
                      <td className="mono small" title={event.source_app_id ?? undefined}>
                        {event.source_app_id ? shortId(event.source_app_id, 12) : <span className="muted">—</span>}
                      </td>
                      <td className="mono small">{event.ip ?? '—'}</td>
                      <td>
                        {detailKeys.length === 0 ? (
                          <span className="muted">—</span>
                        ) : isOpen ? (
                          <div className="detail-json">
                            <button type="button" className="btn btn-small btn-ghost" onClick={() => toggle(event.id)}>
                              Hide
                            </button>
                            <pre className="code-block code-block-small">{JSON.stringify(event.details, null, 2)}</pre>
                          </div>
                        ) : (
                          <button type="button" className="btn btn-small btn-ghost" onClick={() => toggle(event.id)}>
                            View ({detailKeys.length})
                          </button>
                        )}
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
          {nextBeforeId !== null ? (
            <div className="list-foot">
              <span className="muted small">Loaded {events.length} events</span>
              <button type="button" className="btn" onClick={() => void loadMore()} disabled={loadingMore}>
                {loadingMore ? <Spinner label="Loading…" /> : 'Load older events'}
              </button>
            </div>
          ) : null}
        </section>
      ) : null}
    </>
  );
}
