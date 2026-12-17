import { useCallback, useEffect, useState } from 'react';
import { api, describeError } from '../api/client';
import { Link } from '../app/router';
import {
  formatBytes,
  formatDateTime,
  formatMetaValue,
  percent,
  readinessTone,
  summaryStateTone,
  summaryStateLabel,
} from '../app/format';
import { AssetCard } from '../components/AssetCard';
import { PageHeader } from '../components/Layout';
import { Badge, EmptyState, ErrorBanner, LoadingPanel } from '../components/ui';
import type { OverviewResponse, ReadinessResponse, WorkerCheck } from '../types/api';

function WorkerPill({ check }: { check: WorkerCheck | undefined }) {
  if (!check) {
    return <Badge tone="neutral">Unknown</Badge>;
  }
  if (!check.required) {
    return <Badge tone={check.present && !check.stale ? 'ok' : 'neutral'}>{check.present && !check.stale ? 'Healthy (optional)' : 'Not required'}</Badge>;
  }
  if (!check.present) return <Badge tone="warn">Not running</Badge>;
  if (check.stale) return <Badge tone="warn">Heartbeat stale</Badge>;
  return <Badge tone="ok">Healthy</Badge>;
}

export function OverviewPage() {
  const [data, setData] = useState<OverviewResponse | null>(null);
  const [readiness, setReadiness] = useState<ReadinessResponse | null>(null);
  const [readinessError, setReadinessError] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    setReadinessError(null);
    const [overviewResult, readinessResult] = await Promise.allSettled([api.overview(), api.readiness()]);
    if (overviewResult.status === 'fulfilled') {
      setData(overviewResult.value);
    } else {
      setError(describeError(overviewResult.reason));
    }
    if (readinessResult.status === 'fulfilled') {
      setReadiness(readinessResult.value);
    } else {
      setReadiness(null);
      setReadinessError(describeError(readinessResult.reason));
    }
    setLoading(false);
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  return (
    <>
      <PageHeader
        title="Overview"
        subtitle={data ? `Catalogue and storage at a glance · refreshed ${formatDateTime(data.time)}` : 'Catalogue and storage at a glance'}
        actions={
          <button type="button" className="btn" onClick={() => void load()} disabled={loading}>
            Refresh
          </button>
        }
      />
      {error ? <ErrorBanner message={error} onRetry={() => void load()} /> : null}
      {loading && !data ? <LoadingPanel label="Loading overview…" /> : null}
      {data ? (
        <div className="stack">
          <section className="stat-grid" aria-label="Key totals">
            <div className="stat-card">
              <span className="stat-label">Assets</span>
              <strong className="stat-value">{data.totals.assets.toLocaleString()}</strong>
              <span className="stat-sub">{data.totals.local_ready.toLocaleString()} locally ready</span>
            </div>
            <div className="stat-card">
              <span className="stat-label">Asset bytes</span>
              <strong className="stat-value">{formatBytes(data.totals.asset_bytes)}</strong>
              <span className="stat-sub">{formatBytes(data.totals.object_bytes)} on disk after dedup</span>
            </div>
            <div className="stat-card">
              <span className="stat-label">Drive verified</span>
              <strong className="stat-value">{data.totals.remote_verified.toLocaleString()}</strong>
              <span className="stat-sub">
                {data.storage.remote.drive_enabled ? `${data.storage.queue.drive_backlog} queued for upload` : 'Drive replica disabled'}
              </span>
            </div>
            <div className="stat-card">
              <span className="stat-label">Source apps</span>
              <strong className="stat-value">{data.totals.sources.toLocaleString()}</strong>
              <span className="stat-sub">{data.sources.filter((s) => s.enabled).length} enabled</span>
            </div>
            <div className={`stat-card ${data.totals.attention_required > 0 ? 'stat-card-warn' : ''}`}>
              <span className="stat-label">Attention required</span>
              <strong className="stat-value">{data.totals.attention_required.toLocaleString()}</strong>
              <span className="stat-sub">Missing/corrupt local or failed remote copies</span>
            </div>
            <div className="stat-card">
              <span className="stat-label">Failed jobs</span>
              <strong className="stat-value">{data.storage.queue.FAILED.toLocaleString()}</strong>
              <span className="stat-sub">{data.storage.queue.PENDING.toLocaleString()} pending · {data.storage.queue.LEASED.toLocaleString()} leased</span>
            </div>
          </section>

          <section className="panel">
            <div className="panel-head">
              <h2>System health</h2>
              <Link to="/health" className="btn btn-small btn-ghost">
                Health details →
              </Link>
            </div>
            {readiness ? (
              <div className="health-strip">
                <div className="health-status">
                  <Badge tone={readinessTone(readiness.status)}>{readiness.status.toUpperCase()}</Badge>
                  <span className="muted">Readiness checked {formatDateTime(readiness.time)}</span>
                </div>
                <div className="health-checks">
                  <span className="health-item">
                    Database <Badge tone={readiness.checks.database.ok ? 'ok' : 'danger'}>{readiness.checks.database.ok ? 'OK' : 'FAIL'}</Badge>
                  </span>
                  <span className="health-item">
                    Object store <Badge tone={readiness.checks.object_store.ok ? 'ok' : 'danger'}>{readiness.checks.object_store.ok ? 'OK' : 'FAIL'}</Badge>
                  </span>
                  <span className="health-item">
                    Disk <Badge tone={readiness.checks.disk.ok ? 'ok' : 'warn'}>{readiness.checks.disk.ok ? 'OK' : 'LOW SPACE'}</Badge>
                  </span>
                  <span className="health-item">
                    Maintenance worker <WorkerPill check={readiness.checks.workers.maintenance} />
                  </span>
                  <span className="health-item">
                    Drive worker <WorkerPill check={readiness.checks.workers.drive} />
                  </span>
                </div>
              </div>
            ) : (
              <p className="muted">{readinessError ?? 'Readiness information is unavailable.'}</p>
            )}
          </section>

          <div className="two-col">
            <section className="panel">
              <div className="panel-head">
                <h2>Recent ingestions</h2>
                <Link to="/assets" className="btn btn-small btn-ghost">
                  All assets →
                </Link>
              </div>
              {data.recent_assets.length === 0 ? (
                <EmptyState title="No assets yet">
                  Producers submit assets through <span className="mono">POST /v1/ingestions</span> using a source API key. Register a source to get
                  started.
                </EmptyState>
              ) : (
                <div className="asset-grid asset-grid-compact">
                  {data.recent_assets.map((asset) => (
                    <AssetCard key={asset.asset_id} asset={asset} />
                  ))}
                </div>
              )}
            </section>

            <div className="stack">
              <section className="panel">
                <div className="panel-head">
                  <h2>Source applications</h2>
                  <Link to="/sources" className="btn btn-small btn-ghost">
                    Manage →
                  </Link>
                </div>
                {data.sources.length === 0 ? (
                  <p className="muted">No source applications registered.</p>
                ) : (
                  <div className="table-scroll">
                    <table className="data-table">
                      <thead>
                        <tr>
                          <th>Application</th>
                          <th>Status</th>
                          <th className="num">Assets</th>
                          <th>Last ingestion</th>
                        </tr>
                      </thead>
                      <tbody>
                        {data.sources.map((source) => (
                          <tr key={source.slug}>
                            <td>
                              <strong>{source.display_name}</strong>
                              <div className="mono muted small">{source.slug}</div>
                            </td>
                            <td>
                              <Badge tone={source.enabled ? 'ok' : 'neutral'}>{source.enabled ? 'Enabled' : 'Disabled'}</Badge>
                            </td>
                            <td className="num">{source.asset_count.toLocaleString()}</td>
                            <td>{source.last_ingestion_at ? formatDateTime(source.last_ingestion_at) : <span className="muted">Never</span>}</td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}
              </section>

              <section className="panel">
                <h2>Asset types</h2>
                {data.asset_types.length === 0 ? (
                  <p className="muted">No stored asset types yet.</p>
                ) : (
                  <ul className="type-list">
                    {data.asset_types.map((type) => (
                      <li key={type.asset_type}>
                        <Link to={`/assets?asset_type=${encodeURIComponent(type.asset_type)}`} className="type-row">
                          <span className="mono">{type.asset_type}</span>
                          <span className="muted">
                            {type.count} · {formatBytes(type.bytes)}
                          </span>
                        </Link>
                      </li>
                    ))}
                  </ul>
                )}
              </section>
            </div>
          </div>

          <section className="panel">
            <div className="panel-head">
              <h2>Storage snapshot</h2>
              <Link to="/storage" className="btn btn-small btn-ghost">
                Storage &amp; jobs →
              </Link>
            </div>
            <div className="kv-grid">
              <div>
                <span className="muted">Local object store</span>
                <strong>
                  {data.storage.local.objects.count} objects · {formatBytes(data.storage.local.objects.bytes)}
                </strong>
              </div>
              <div>
                <span className="muted">Local state</span>
                <strong>
                  READY {data.storage.local.by_state.READY ?? 0} · MISSING {data.storage.local.by_state.MISSING ?? 0} · CORRUPT{' '}
                  {data.storage.local.by_state.CORRUPT ?? 0}
                </strong>
              </div>
              <div>
                <span className="muted">Disk free</span>
                <strong className={data.storage.local.disk.low_space ? 'text-danger' : ''}>
                  {formatBytes(data.storage.local.disk.free_bytes)} of {formatBytes(data.storage.local.disk.total_bytes)}
                </strong>
              </div>
              <div>
                <span className="muted">Drive replica</span>
                <strong>
                  {data.storage.remote.drive_enabled
                    ? data.storage.remote.drive_configured
                      ? 'Enabled and authorized'
                      : 'Enabled — authorization pending'
                    : 'Disabled (local-only)'}
                </strong>
              </div>
            </div>
            {data.storage.local.disk.low_space ? (
              <div className="banner banner-warn" role="alert" style={{ marginTop: 12 }}>
                <div className="banner-text">
                  <strong>Low disk space.</strong> Free space is below the configured minimum threshold ({formatBytes(data.storage.local.disk.min_free_bytes)}).
                </div>
              </div>
            ) : null}
            <div className="disk-bar" aria-hidden="true" style={{ marginTop: 14 }}>
              <div
                className={`disk-bar-fill ${data.storage.local.disk.low_space ? 'disk-bar-danger' : ''}`}
                style={{ width: `${percent(data.storage.local.disk.used_bytes, data.storage.local.disk.total_bytes)}%` }}
              />
            </div>
          </section>

          <section className="panel">
            <h2>Recent catalogue rows</h2>
            <div className="table-scroll">
              <table className="data-table">
                <thead>
                  <tr>
                    <th>Asset</th>
                    <th>Source</th>
                    <th>Type</th>
                    <th className="num">Size</th>
                    <th>State</th>
                    <th>Received</th>
                  </tr>
                </thead>
                <tbody>
                  {data.recent_assets.map((asset) => (
                    <tr key={asset.asset_id}>
                      <td>
                        <Link to={`/assets/${asset.asset_id}`}>{asset.filename}</Link>
                        <div className="mono muted small">{asset.asset_id}</div>
                      </td>
                      <td>
                        <span className="chip chip-source">{asset.source_app}</span>
                      </td>
                      <td className="mono">{asset.asset_type}</td>
                      <td className="num">{formatBytes(asset.size_bytes)}</td>
                      <td>
                        <Badge tone={summaryStateTone(asset.summary_state)}>{summaryStateLabel(asset.summary_state)}</Badge>
                      </td>
                      <td>{formatDateTime(asset.received_at)}</td>
                    </tr>
                  ))}
                  {data.recent_assets.length === 0 ? (
                    <tr>
                      <td colSpan={6} className="muted">
                        No assets ingested yet.
                      </td>
                    </tr>
                  ) : null}
                </tbody>
              </table>
            </div>
            {data.asset_types.length > 0 ? (
              <p className="muted small-note">
                Metadata shown anywhere in this UI is recorded as supplied by the producer (for example {formatMetaValue(data.asset_types[0].asset_type)} counts are
                catalogue totals, not source-database facts).
              </p>
            ) : null}
          </section>
        </div>
      ) : null}
    </>
  );
}
