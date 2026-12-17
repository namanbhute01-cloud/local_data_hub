import { useCallback, useEffect, useState } from 'react';
import { api, describeError } from '../api/client';
import { Link } from '../app/router';
import { formatAge, formatBytes, formatDateTime, readinessTone, shortId } from '../app/format';
import { PageHeader } from '../components/Layout';
import { Badge, EmptyState, ErrorBanner, LoadingPanel, Notice } from '../components/ui';
import type { AuditEvent, Job, LivenessResponse, Page, ReadinessResponse, StorageStatus } from '../types/api';

function CheckRow({
  name,
  ok,
  detail,
  optional,
}: {
  name: string;
  ok: boolean;
  detail: string;
  optional?: boolean;
}) {
  return (
    <div className="check-row">
      <div className="check-name">
        <Badge tone={ok ? 'ok' : optional ? 'neutral' : 'warn'}>{ok ? 'OK' : optional ? 'OPTIONAL' : 'ATTENTION'}</Badge>
        <strong>{name}</strong>
      </div>
      <span className="muted small">{detail}</span>
    </div>
  );
}

export function HealthPage() {
  const [readiness, setReadiness] = useState<ReadinessResponse | null>(null);
  const [storage, setStorage] = useState<StorageStatus | null>(null);
  const [liveness, setLiveness] = useState<LivenessResponse | null>(null);
  const [failedJobs, setFailedJobs] = useState<Page<Job> | null>(null);
  const [loginFailures, setLoginFailures] = useState<AuditEvent[] | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [partialErrors, setPartialErrors] = useState<string[]>([]);
  const [updatedAt, setUpdatedAt] = useState<string>(() => new Date().toISOString());

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    const results = await Promise.allSettled([
      api.readiness(),
      api.storageStatus(),
      api.liveness(),
      api.listJobs({ state: 'FAILED', limit: 5, page: 1 }),
      api.listAudit({ event_type: 'auth.login_failed', limit: 5 }),
    ]);
    const errors: string[] = [];
    if (results[0].status === 'fulfilled') {
      setReadiness(results[0].value);
    } else {
      setReadiness(null);
      errors.push(`Readiness: ${describeError(results[0].reason)}`);
    }
    if (results[1].status === 'fulfilled') {
      setStorage(results[1].value);
    } else {
      setStorage(null);
      errors.push(`Storage status: ${describeError(results[1].reason)}`);
    }
    if (results[2].status === 'fulfilled') {
      setLiveness(results[2].value);
    } else {
      setLiveness(null);
      errors.push(`Liveness: ${describeError(results[2].reason)}`);
    }
    if (results[3].status === 'fulfilled') {
      setFailedJobs(results[3].value);
    } else {
      setFailedJobs(null);
      errors.push(`Failed jobs: ${describeError(results[3].reason)}`);
    }
    if (results[4].status === 'fulfilled') {
      setLoginFailures(results[4].value.items);
    } else {
      setLoginFailures(null);
      errors.push(`Login failures: ${describeError(results[4].reason)}`);
    }
    if (results.every((r) => r.status === 'rejected')) {
      setError(errors[0] ?? 'Health checks could not be loaded.');
    }
    setPartialErrors(errors);
    setUpdatedAt(new Date().toISOString());
    setLoading(false);
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const readinessWorkers = readiness ? Object.entries(readiness.checks.workers) : [];
  const backups = storage?.backups;

  return (
    <>
      <PageHeader
        title="System health"
        subtitle="Readiness checks, worker heartbeats, backup status and recent errors."
        actions={
          <>
            <Link to="/storage" className="btn btn-ghost">
              Storage &amp; jobs →
            </Link>
            <button type="button" className="btn" onClick={() => void load()} disabled={loading}>
              Refresh
            </button>
          </>
        }
      />

      {error ? <ErrorBanner message={error} onRetry={() => void load()} /> : null}
      {partialErrors.length > 0 && !error ? (
        <Notice tone="warn" title="Some health panels could not be refreshed.">
          {partialErrors.join(' · ')}
        </Notice>
      ) : null}
      {loading && !readiness && !storage ? <LoadingPanel label="Checking system health…" /> : null}

      <div className="stack">
        {readiness ? (
          <section className={`panel readiness-panel readiness-${readiness.status}`}>
            <div className="readiness-head">
              <div>
                <span className="muted small">Aggregate readiness</span>
                <div className="readiness-status">
                  <Badge tone={readinessTone(readiness.status)}>{readiness.status.toUpperCase()}</Badge>
                  <span className="muted small">checked {formatDateTime(readiness.time)}</span>
                </div>
              </div>
              <p className="muted readiness-note">
                {readiness.status === 'ok'
                  ? 'Database and object store are healthy; disk headroom is sufficient and all required workers have fresh heartbeats.'
                  : readiness.status === 'degraded'
                    ? 'The hub is serving requests but one or more non-critical checks need attention (disk headroom or worker heartbeat).'
                    : 'A critical check failed (database or object store). Requests that depend on storage may fail.'}
              </p>
            </div>
            <div className="check-grid">
              <CheckRow
                name="Database"
                ok={readiness.checks.database.ok}
                detail={readiness.checks.database.ok ? `schema version ${readiness.checks.database.schema_version ?? '—'}` : readiness.checks.database.error ?? 'query failed'}
              />
              <CheckRow name="Object store" ok={readiness.checks.object_store.ok} detail={readiness.checks.object_store.ok ? 'writable' : 'not writable'} />
              <CheckRow
                name="Disk headroom"
                ok={readiness.checks.disk.ok}
                detail={
                  readiness.checks.disk.ok
                    ? `${formatBytes(readiness.checks.disk.free_bytes)} free (reserve ${formatBytes(readiness.checks.disk.min_free_bytes)})`
                    : `low space: ${formatBytes(readiness.checks.disk.free_bytes)} free, reserve ${formatBytes(readiness.checks.disk.min_free_bytes)}`
                }
              />
              {readinessWorkers.map(([name, check]) => (
                <CheckRow
                  key={name}
                  name={`${name === 'drive' ? 'Drive' : 'Maintenance'} worker`}
                  ok={check.ok}
                  optional={!check.required}
                  detail={
                    !check.present
                      ? check.required
                        ? 'no heartbeat recorded'
                        : 'not running (optional while Drive is disabled)'
                      : check.stale
                        ? `stale heartbeat (${formatAge(check.age_seconds)})`
                        : `heartbeat ${formatAge(check.age_seconds)} (pid ${check.pid ?? '—'})`
                  }
                />
              ))}
            </div>
            <p className="muted small-note">
              <span className="mono">GET /health/ready</span> requires owner authentication. <span className="mono">GET /health/live</span> is a minimal public liveness probe.
            </p>
          </section>
        ) : null}

        <div className="two-col">
          <section className="panel">
            <div className="panel-head">
              <h2>Service liveness</h2>
              {liveness ? <Badge tone={liveness.status === 'ok' ? 'ok' : 'warn'}>{liveness.status.toUpperCase()}</Badge> : <Badge tone="neutral">Unreachable</Badge>}
            </div>
            {liveness ? (
              <dl className="kv-list">
                <div>
                  <dt>Service</dt>
                  <dd className="mono">{liveness.service}</dd>
                </div>
                <div>
                  <dt>Liveness time</dt>
                  <dd>{formatDateTime(liveness.time)}</dd>
                </div>
                <div>
                  <dt>Dashboard refreshed</dt>
                  <dd>{formatDateTime(updatedAt)}</dd>
                </div>
                <div>
                  <dt>API reference</dt>
                  <dd>
                    <a href="/api/docs" target="_blank" rel="noopener noreferrer">
                      OpenAPI docs (/api/docs)
                    </a>
                  </dd>
                </div>
              </dl>
            ) : (
              <p className="muted">Liveness endpoint did not respond.</p>
            )}
          </section>

          <section className="panel">
            <div className="panel-head">
              <h2>Last backup</h2>
              {backups && backups.count > 0 ? <Badge tone="info">{backups.count} stored</Badge> : <Badge tone="warn">None recorded</Badge>}
            </div>
            {backups?.latest ? (
              <>
                <dl className="kv-list">
                  <div>
                    <dt>Backup name</dt>
                    <dd className="mono break-all">{backups.latest.backup_name}</dd>
                  </div>
                  <div>
                    <dt>Created at</dt>
                    <dd>{formatDateTime(backups.latest.created_at)}</dd>
                  </div>
                  <div>
                    <dt>Contents</dt>
                    <dd>
                      {backups.latest.assets_count ?? '—'} assets · {backups.latest.objects_count ?? '—'} objects
                    </dd>
                  </div>
                  <div>
                    <dt>Missing objects at backup</dt>
                    <dd className={backups.latest.missing_objects ? 'text-danger' : ''}>{backups.latest.missing_objects ?? 0}</dd>
                  </div>
                </dl>
                {backups.latest.missing_objects ? (
                  <Notice tone="warn" title="Backup recorded missing local objects.">
                    Review object integrity before relying on this backup.
                  </Notice>
                ) : null}
              </>
            ) : (
              <p className="muted">
                No backup directories were found in the default backups folder. Run <span className="mono">ldh backup</span> or enable the backup systemd timer.
                Keep at least one copy on a separate physical device.
              </p>
            )}
          </section>
        </div>

        <div className="two-col">
          <section className="panel">
            <div className="panel-head">
              <h2>Recent failed jobs</h2>
              <Link to="/storage" className="btn btn-small btn-ghost">
                All jobs →
              </Link>
            </div>
            {failedJobs && failedJobs.items.length > 0 ? (
              <div className="table-scroll">
                <table className="data-table">
                  <thead>
                    <tr>
                      <th>Job</th>
                      <th>Asset</th>
                      <th>Error</th>
                      <th>Updated</th>
                    </tr>
                  </thead>
                  <tbody>
                    {failedJobs.items.map((job) => (
                      <tr key={job.job_id}>
                        <td>
                          <span className="mono small">{job.job_type}</span>
                          <div className="muted small mono">{shortId(job.job_id, 14)}</div>
                        </td>
                        <td>
                          {job.asset_id ? (
                            <Link to={`/assets/${job.asset_id}`}>{job.asset_filename ?? shortId(job.asset_id, 14)}</Link>
                          ) : (
                            <span className="muted">—</span>
                          )}
                        </td>
                        <td className="error-cell">
                          <span className="text-danger small">{job.last_error ?? '—'}</span>
                        </td>
                        <td>{formatDateTime(job.updated_at)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            ) : (
              <EmptyState title="No failed jobs">Failed background jobs will be listed here for operator action.</EmptyState>
            )}
          </section>

          <section className="panel">
            <div className="panel-head">
              <h2>Recent failed logins</h2>
              <Link to="/audit" className="btn btn-small btn-ghost">
                Audit log →
              </Link>
            </div>
            {loginFailures && loginFailures.length > 0 ? (
              <div className="table-scroll">
                <table className="data-table">
                  <thead>
                    <tr>
                      <th>When</th>
                      <th>Username attempted</th>
                      <th>Client IP</th>
                    </tr>
                  </thead>
                  <tbody>
                    {loginFailures.map((event) => (
                      <tr key={event.id}>
                        <td>{formatDateTime(event.occurred_at)}</td>
                        <td className="mono small">{event.actor_id ?? '—'}</td>
                        <td className="mono small">{event.ip ?? '—'}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            ) : (
              <EmptyState title="No failed logins recorded">Authentication failures are rate-limited and written to the audit trail.</EmptyState>
            )}
          </section>
        </div>

        {storage ? (
          <section className="panel">
            <h2>Worker heartbeats</h2>
            <div className="two-col worker-grid">
              {Object.entries(storage.workers).map(([name, beat]) => (
                <div key={name} className="worker-card">
                  <div className="worker-head">
                    <strong>{name === 'drive' ? 'Drive' : 'Maintenance'} worker</strong>
                    <Badge tone={beat.present && !beat.stale ? 'ok' : beat.present ? 'warn' : 'neutral'}>
                      {beat.present && !beat.stale ? 'Healthy' : beat.present ? 'Stale' : 'Not running'}
                    </Badge>
                  </div>
                  <dl className="kv-list kv-list-compact">
                    <div>
                      <dt>Last seen</dt>
                      <dd>{beat.present ? `${formatDateTime(beat.last_seen)} (${formatAge(beat.age_seconds)})` : '—'}</dd>
                    </div>
                    <div>
                      <dt>Worker ID</dt>
                      <dd className="mono small break-all">{beat.worker_id ?? '—'}</dd>
                    </div>
                    <div>
                      <dt>PID</dt>
                      <dd className="mono">{beat.pid ?? '—'}</dd>
                    </div>
                  </dl>
                </div>
              ))}
            </div>
          </section>
        ) : null}
      </div>
    </>
  );
}
