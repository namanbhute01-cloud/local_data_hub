import { useCallback, useEffect, useState } from 'react';
import { ApiError, api, describeError } from '../api/client';
import { Link } from '../app/router';
import { formatAge, formatBytes, formatDateTime, humanLabel, jobStateTone, percent, remoteStateTone, shortId } from '../app/format';
import { PageHeader } from '../components/Layout';
import { Badge, EmptyState, ErrorBanner, LoadingPanel, Notice, Pagination, Spinner } from '../components/ui';
import type { Job, Page, StorageStatus, WorkerHeartbeat } from '../types/api';

const JOB_STATES = ['PENDING', 'LEASED', 'DONE', 'FAILED', 'CANCELLED'];
const JOB_TYPES = ['thumbnail', 'integrity_check', 'drive_upload', 'drive_verify'];

function Meter({ label, used, limit, detail }: { label: string; used: number; limit: number; detail: string }) {
  const pct = percent(used, limit);
  const over = limit > 0 && used > limit;
  return (
    <div className="meter">
      <div className="meter-head">
        <span>{label}</span>
        <span className="muted">{detail}</span>
      </div>
      <div className="disk-bar" aria-hidden="true">
        <div className={`disk-bar-fill ${over ? 'disk-bar-danger' : ''}`} style={{ width: `${pct}%` }} />
      </div>
    </div>
  );
}

function WorkerCard({ name, heartbeat }: { name: string; heartbeat: WorkerHeartbeat | undefined }) {
  const healthy = heartbeat?.present && !heartbeat.stale;
  return (
    <div className="worker-card">
      <div className="worker-head">
        <strong>{humanLabel(name)} worker</strong>
        <Badge tone={healthy ? 'ok' : heartbeat?.present ? 'warn' : 'neutral'}>
          {healthy ? 'Healthy' : heartbeat?.present ? 'Heartbeat stale' : 'No heartbeat'}
        </Badge>
      </div>
      {heartbeat?.present ? (
        <dl className="kv-list kv-list-compact">
          <div>
            <dt>Last seen</dt>
            <dd>
              {formatDateTime(heartbeat.last_seen)} <span className="muted">({formatAge(heartbeat.age_seconds)})</span>
            </dd>
          </div>
          <div>
            <dt>Worker ID</dt>
            <dd className="mono small break-all">{heartbeat.worker_id ?? '—'}</dd>
          </div>
          <div>
            <dt>PID</dt>
            <dd className="mono">{heartbeat.pid ?? '—'}</dd>
          </div>
        </dl>
      ) : (
        <p className="muted small-note">This worker has not reported a heartbeat yet.</p>
      )}
    </div>
  );
}

export function StoragePage() {
  const [storage, setStorage] = useState<StorageStatus | null>(null);
  const [storageLoading, setStorageLoading] = useState(true);
  const [storageError, setStorageError] = useState<string | null>(null);

  const [jobState, setJobState] = useState('');
  const [jobType, setJobType] = useState('');
  const [jobPage, setJobPage] = useState(1);
  const [jobs, setJobs] = useState<Page<Job> | null>(null);
  const [jobsLoading, setJobsLoading] = useState(true);
  const [jobsError, setJobsError] = useState<string | null>(null);
  const [jobsNotice, setJobsNotice] = useState<string | null>(null);
  const [retryingId, setRetryingId] = useState<string | null>(null);

  const loadStorage = useCallback(async () => {
    setStorageLoading(true);
    setStorageError(null);
    try {
      setStorage(await api.storageStatus());
    } catch (err) {
      setStorageError(describeError(err));
    } finally {
      setStorageLoading(false);
    }
  }, []);

  const loadJobs = useCallback(async () => {
    setJobsLoading(true);
    setJobsError(null);
    try {
      setJobs(
        await api.listJobs({
          state: jobState || undefined,
          job_type: jobType || undefined,
          page: jobPage,
          limit: 15,
        }),
      );
    } catch (err) {
      setJobsError(describeError(err));
    } finally {
      setJobsLoading(false);
    }
  }, [jobState, jobType, jobPage]);

  useEffect(() => {
    void loadStorage();
  }, [loadStorage]);

  useEffect(() => {
    void loadJobs();
  }, [loadJobs]);

  const refreshAll = () => {
    void loadStorage();
    void loadJobs();
  };

  const retryJob = async (job: Job) => {
    setRetryingId(job.job_id);
    setJobsNotice(null);
    setJobsError(null);
    try {
      await api.retryJob(job.job_id);
      setJobsNotice(`Retry requested for ${job.job_type} job ${shortId(job.job_id, 14)}. It will run on the next worker poll.`);
      await Promise.all([loadJobs(), loadStorage()]);
    } catch (err) {
      if (err instanceof ApiError && err.code === 'drive_not_configured') {
        setJobsError('Drive replication is not enabled on this hub, so drive jobs cannot be retried.');
      } else {
        setJobsError(describeError(err));
      }
    } finally {
      setRetryingId(null);
    }
  };

  const diskPct = storage ? percent(storage.local.disk.used_bytes, storage.local.disk.total_bytes) : 0;

  return (
    <>
      <PageHeader
        title="Storage & jobs"
        subtitle="Local object store, optional Drive replica, bounded caches and the durable job queue."
        actions={
          <button type="button" className="btn" onClick={refreshAll} disabled={storageLoading || jobsLoading}>
            Refresh
          </button>
        }
      />

      {storageError ? <ErrorBanner message={storageError} onRetry={() => void loadStorage()} /> : null}
      {storageLoading && !storage ? <LoadingPanel label="Loading storage status…" /> : null}

      {storage ? (
        <div className="stack">
          {storage.local.disk.low_space ? (
            <Notice tone="warn" title="Low disk space.">
              Free space ({formatBytes(storage.local.disk.free_bytes)}) is below the configured minimum reserve of {formatBytes(storage.local.disk.min_free_bytes)}.
              Ingestion may be rejected until space is freed.
            </Notice>
          ) : null}

          <section className="stat-grid" aria-label="Storage totals">
            <div className="stat-card">
              <span className="stat-label">Catalogue assets</span>
              <strong className="stat-value">{storage.local.assets.toLocaleString()}</strong>
              <span className="stat-sub">{formatBytes(storage.local.asset_bytes)} of asset bytes</span>
            </div>
            <div className="stat-card">
              <span className="stat-label">Object store</span>
              <strong className="stat-value">{formatBytes(storage.local.objects.bytes)}</strong>
              <span className="stat-sub">
                {storage.local.objects.count.toLocaleString()} unique object{storage.local.objects.count === 1 ? '' : 's'} (deduplicated by SHA-256)
              </span>
            </div>
            <div className="stat-card">
              <span className="stat-label">Staging</span>
              <strong className="stat-value">{formatBytes(storage.local.staging.bytes)}</strong>
              <span className="stat-sub">{storage.local.staging.count.toLocaleString()} in-flight upload file(s)</span>
            </div>
            <div className={`stat-card ${storage.local.disk.low_space ? 'stat-card-warn' : ''}`}>
              <span className="stat-label">Disk free</span>
              <strong className="stat-value">{formatBytes(storage.local.disk.free_bytes)}</strong>
              <span className="stat-sub">of {formatBytes(storage.local.disk.total_bytes)} total</span>
            </div>
          </section>

          <div className="two-col">
            <section className="panel">
              <h2>Local storage &amp; caches</h2>
              <div className="stack-sm">
                <Meter
                  label="Thumbnail cache"
                  used={storage.local.cache.thumbnails.bytes}
                  limit={storage.local.cache.thumbnails.limit_bytes}
                  detail={`${formatBytes(storage.local.cache.thumbnails.bytes)} / ${formatBytes(storage.local.cache.thumbnails.limit_bytes)} · ${storage.local.cache.thumbnails.count} files`}
                />
                <Meter
                  label="Remote media cache"
                  used={storage.local.cache.remote_media.bytes}
                  limit={storage.local.cache.remote_media.limit_bytes}
                  detail={`${formatBytes(storage.local.cache.remote_media.bytes)} / ${formatBytes(storage.local.cache.remote_media.limit_bytes)} · ${storage.local.cache.remote_media.count} files`}
                />
                <Meter
                  label="Filesystem usage"
                  used={storage.local.disk.used_bytes ?? 0}
                  limit={storage.local.disk.total_bytes ?? 0}
                  detail={`${diskPct.toFixed(1)}% used · reserve ${formatBytes(storage.local.disk.min_free_bytes)}`}
                />
              </div>
              <h3 style={{ marginTop: 18 }}>Local state breakdown</h3>
              <div className="tag-list">
                {Object.entries(storage.local.by_state).map(([state, count]) => (
                  <span key={state} className="state-count">
                    <Badge tone={state === 'READY' ? 'ok' : state === 'CORRUPT' ? 'danger' : state === 'MISSING' ? 'warn' : 'neutral'}>{state}</Badge>
                    <strong>{count}</strong>
                  </span>
                ))}
              </div>
              <p className="muted small-note">
                Cache pruning deletes only derived thumbnail/remote-cache files. Stored original objects are never deleted automatically in v1.
              </p>
            </section>

            <section className="panel">
              <h2>Google Drive replica</h2>
              <div className="badge-row">
                <Badge tone={storage.remote.drive_enabled ? 'info' : 'neutral'}>{storage.remote.drive_enabled ? 'Enabled' : 'Disabled'}</Badge>
                <Badge tone={storage.remote.drive_configured ? 'ok' : 'neutral'}>
                  {storage.remote.drive_configured ? 'Token present' : 'No authorization token'}
                </Badge>
                <Badge tone={storage.remote.drive_root_folder_configured ? 'ok' : 'neutral'}>
                  {storage.remote.drive_root_folder_configured ? 'Root folder configured' : 'Root folder not configured'}
                </Badge>
              </div>
              <div className="table-scroll" style={{ marginTop: 12 }}>
                <table className="data-table">
                  <thead>
                    <tr>
                      <th>Remote state</th>
                      <th className="num">Assets</th>
                    </tr>
                  </thead>
                  <tbody>
                    {Object.entries(storage.remote.by_state).map(([state, count]) => (
                      <tr key={state}>
                        <td>
                          <Badge tone={remoteStateTone(state)}>{state}</Badge>
                        </td>
                        <td className="num">{count}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
              <p className="muted small-note">
                A copy is marked <span className="mono">VERIFIED</span> only after remote metadata/checksum verification succeeds. Removing local objects after
                replication is not implemented in v1; a verified Drive copy is an additional replica.
              </p>
            </section>
          </div>

          <section className="panel">
            <h2>Workers</h2>
            <div className="two-col worker-grid">
              <WorkerCard name="maintenance" heartbeat={storage.workers.maintenance} />
              <WorkerCard name="drive" heartbeat={storage.workers.drive} />
            </div>
          </section>

          <section className="panel">
            <h2>Queue summary</h2>
            <div className="queue-grid">
              {JOB_STATES.map((state) => (
                <button
                  type="button"
                  key={state}
                  className={`queue-card ${jobState === state ? 'selected' : ''}`}
                  onClick={() => {
                    setJobState(jobState === state ? '' : state);
                    setJobPage(1);
                  }}
                  title={`Filter jobs by ${state}`}
                >
                  <span className="queue-label">{state}</span>
                  <strong>{storage.queue[state as keyof typeof storage.queue] as number}</strong>
                </button>
              ))}
              <div className="queue-card queue-card-static">
                <span className="queue-label">Drive backlog</span>
                <strong>{storage.queue.drive_backlog}</strong>
              </div>
            </div>
            {Object.keys(storage.queue.failed_by_type).length > 0 ? (
              <div className="tag-list" style={{ marginTop: 12 }}>
                <span className="muted small">Failed by type:</span>
                {Object.entries(storage.queue.failed_by_type).map(([type, count]) => (
                  <span key={type} className="chip mono">
                    {type}: {count}
                  </span>
                ))}
              </div>
            ) : null}
            <p className="muted small-note">Select a queue state card to filter the job list below.</p>
          </section>
        </div>
      ) : null}

      <section className="panel" style={{ marginTop: 18 }}>
        <div className="panel-head">
          <h2>Jobs</h2>
          <div className="inline-controls">
            <label className="inline-field">
              <span>State</span>
              <select
                value={jobState}
                onChange={(e) => {
                  setJobState(e.target.value);
                  setJobPage(1);
                }}
              >
                <option value="">All states</option>
                {JOB_STATES.map((state) => (
                  <option key={state} value={state}>
                    {state}
                  </option>
                ))}
              </select>
            </label>
            <label className="inline-field">
              <span>Type</span>
              <select
                value={jobType}
                onChange={(e) => {
                  setJobType(e.target.value);
                  setJobPage(1);
                }}
              >
                <option value="">All types</option>
                {JOB_TYPES.map((type) => (
                  <option key={type} value={type}>
                    {type}
                  </option>
                ))}
              </select>
            </label>
            <button type="button" className="btn btn-small" onClick={() => void loadJobs()} disabled={jobsLoading}>
              Refresh jobs
            </button>
          </div>
        </div>

        {jobsNotice ? <Notice tone="ok">{jobsNotice}</Notice> : null}
        {jobsError ? <ErrorBanner message={jobsError} onRetry={() => void loadJobs()} /> : null}

        {jobsLoading && !jobs ? <LoadingPanel label="Loading jobs…" /> : null}
        {jobs && jobs.items.length === 0 ? (
          <EmptyState title="No jobs match these filters">
            Background work (thumbnails, integrity checks, Drive uploads/verifications) appears here when queued.
          </EmptyState>
        ) : null}
        {jobs && jobs.items.length > 0 ? (
          <>
            <div className="table-scroll">
              <table className="data-table jobs-table">
                <thead>
                  <tr>
                    <th>Job</th>
                    <th>Type</th>
                    <th>State</th>
                    <th>Asset</th>
                    <th className="num">Attempts</th>
                    <th>Last error</th>
                    <th>Available</th>
                    <th />
                  </tr>
                </thead>
                <tbody>
                  {jobs.items.map((job) => (
                    <tr key={job.job_id}>
                      <td className="mono small" title={job.job_id}>
                        {shortId(job.job_id, 14)}
                        <div className="muted">created {formatDateTime(job.created_at)}</div>
                      </td>
                      <td className="mono small">{job.job_type}</td>
                      <td>
                        <Badge tone={jobStateTone(job.state)}>{job.state}</Badge>
                        {job.lease_owner && job.state === 'LEASED' ? (
                          <div className="muted small mono" title={job.lease_owner}>
                            lease {shortId(job.lease_owner, 16)}
                          </div>
                        ) : null}
                      </td>
                      <td>
                        {job.asset_id ? (
                          <>
                            <Link to={`/assets/${job.asset_id}`} className="break-all">
                              {job.asset_filename ?? job.asset_id}
                            </Link>
                            {job.source_app ? <div className="muted small">{job.source_app} · {job.asset_type}</div> : null}
                          </>
                        ) : (
                          <span className="muted">—</span>
                        )}
                      </td>
                      <td className="num">
                        {job.attempts}/{job.max_attempts}
                      </td>
                      <td className="error-cell" title={job.last_error ?? undefined}>
                        {job.last_error ? <span className="text-danger mono small">{job.last_error}</span> : <span className="muted">—</span>}
                      </td>
                      <td title={job.available_at}>{formatDateTime(job.available_at)}</td>
                      <td className="cell-actions">
                        {job.state === 'FAILED' ? (
                          <button
                            type="button"
                            className="btn btn-small btn-primary"
                            onClick={() => void retryJob(job)}
                            disabled={retryingId !== null}
                          >
                            {retryingId === job.job_id ? <Spinner /> : 'Retry'}
                          </button>
                        ) : null}
                      </td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
            <Pagination
              page={jobs.page}
              pages={jobs.pages}
              total={jobs.total}
              onChange={(page) => setJobPage(page)}
            />
          </>
        ) : null}
      </section>
    </>
  );
}
