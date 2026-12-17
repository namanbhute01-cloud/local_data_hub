import { useCallback, useEffect, useState } from 'react';
import { ApiError, api, describeError } from '../api/client';
import { Link } from '../app/router';
import {
  formatBytes,
  formatDateTime,
  formatMetaValue,
  humanLabel,
  localStateTone,
  remoteStateTone,
  shortId,
  summaryStateLabel,
  summaryStateTone,
} from '../app/format';
import { ContentPreview } from '../components/ContentPreview';
import { PageHeader } from '../components/Layout';
import { Badge, CopyButton, EmptyState, ErrorBanner, LoadingPanel, Notice, Spinner } from '../components/ui';
import type { AssetDetail, VerifyResult } from '../types/api';

interface ActionNotice {
  tone: 'ok' | 'warn' | 'danger' | 'info';
  title: string;
  text?: string;
}

function safeHttpUrl(value: string | null): string | null {
  if (!value) return null;
  try {
    const url = new URL(value);
    return url.protocol === 'http:' || url.protocol === 'https:' ? value : null;
  } catch {
    return null;
  }
}

export function AssetDetailPage({ assetId }: { assetId: string }) {
  const [detail, setDetail] = useState<AssetDetail | null>(null);
  const [loading, setLoading] = useState(true);
  const [loadError, setLoadError] = useState<string | null>(null);
  const [notFound, setNotFound] = useState(false);
  const [notice, setNotice] = useState<ActionNotice | null>(null);
  const [busy, setBusy] = useState<'verify' | 'replicate' | null>(null);
  const [lastVerify, setLastVerify] = useState<VerifyResult | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setLoadError(null);
    setNotFound(false);
    try {
      const response = await api.getAsset(assetId);
      setDetail(response);
    } catch (err) {
      if (err instanceof ApiError && err.status === 404) {
        setNotFound(true);
      } else {
        setLoadError(describeError(err));
      }
    } finally {
      setLoading(false);
    }
  }, [assetId]);

  useEffect(() => {
    setDetail(null);
    setNotice(null);
    setLastVerify(null);
    void load();
  }, [load]);

  const runVerify = async () => {
    if (!detail || busy) return;
    setBusy('verify');
    setNotice(null);
    try {
      const result = await api.verifyAsset(detail.asset_id);
      setLastVerify(result);
      if (result.state === 'READY') {
        setNotice({
          tone: 'ok',
          title: 'Local integrity verified.',
          text: `SHA-256 matches the catalogue (${shortId(result.expected_sha256, 16)}). Checked ${formatDateTime(result.checked_at)}.`,
        });
      } else {
        setNotice({
          tone: 'danger',
          title: `Local integrity check reported ${result.state}.`,
          text:
            result.state === 'MISSING'
              ? 'The local object file is missing. A verified Drive copy (if present) can still serve content.'
              : 'The local object bytes do not match the recorded SHA-256. Do not treat the local copy as trusted.',
        });
      }
      await load();
    } catch (err) {
      setNotice({ tone: 'danger', title: 'Verification request failed.', text: describeError(err) });
    } finally {
      setBusy(null);
    }
  };

  const runReplicate = async () => {
    if (!detail || busy) return;
    setBusy('replicate');
    setNotice(null);
    try {
      const result = await api.replicateAsset(detail.asset_id);
      if (result.queued) {
        setNotice({
          tone: 'info',
          title: 'Queued for Drive replication.',
          text: result.job_id ? `Job ${result.job_id} will upload and verify the bytes with the Drive provider.` : 'A worker will upload and verify the bytes.',
        });
      } else {
        setNotice({ tone: 'ok', title: 'Already verified in Google Drive.', text: 'No new upload was queued.' });
      }
      await load();
    } catch (err) {
      if (err instanceof ApiError && err.code === 'drive_not_configured') {
        setNotice({
          tone: 'info',
          title: 'Drive replication is not enabled on this hub.',
          text: 'Set LDH_DRIVE_ENABLED and authorize the Drive provider to replicate assets.',
        });
      } else if (err instanceof ApiError && err.code === 'local_object_not_ready') {
        setNotice({ tone: 'warn', title: 'Local object is not ready.', text: 'Only locally READY assets can be replicated.' });
      } else {
        setNotice({ tone: 'danger', title: 'Replication request failed.', text: describeError(err) });
      }
    } finally {
      setBusy(null);
    }
  };

  if (notFound) {
    return (
      <>
        <PageHeader title="Asset not found" />
        <div className="panel">
          <EmptyState
            title="No asset with that ID"
            action={
              <Link to="/assets" className="btn btn-primary">
                Back to assets
              </Link>
            }
          >
            The asset may be an unfinalized placeholder that expired, or the identifier is incorrect.
          </EmptyState>
        </div>
      </>
    );
  }

  if (loading && !detail) {
    return (
      <>
        <PageHeader title="Asset detail" subtitle={assetId} />
        <LoadingPanel label="Loading asset…" />
      </>
    );
  }

  if (loadError && !detail) {
    return (
      <>
        <PageHeader title="Asset detail" subtitle={assetId} />
        <ErrorBanner message={loadError} onRetry={() => void load()} />
      </>
    );
  }

  if (!detail) return null;

  const sourceHref = safeHttpUrl(detail.source_url);
  const metaEntries = Object.entries(detail.metadata);
  const localAvailable = detail.availability.local;
  const driveAvailable = detail.availability.google_drive;
  const driveDisabled = detail.remote_state === 'NOT_CONFIGURED';

  return (
    <>
      <div className="crumb-row">
        <Link to="/assets" className="back-link">
          ← Back to assets
        </Link>
      </div>
      <PageHeader
        title={detail.filename}
        subtitle={
          <span className="detail-subtitle">
            <span className="mono">{detail.asset_id}</span>
            <span className="dot">·</span>
            <span>{detail.source_app}</span>
            <span className="dot">·</span>
            <span>{formatBytes(detail.size_bytes)}</span>
          </span>
        }
        actions={
          <>
            <a className="btn btn-primary" href={detail.urls.download}>
              Download original
            </a>
            <button type="button" className="btn" onClick={() => void runVerify()} disabled={busy !== null}>
              {busy === 'verify' ? <Spinner label="Verifying…" /> : 'Verify local copy'}
            </button>
            <button
              type="button"
              className="btn"
              onClick={() => void runReplicate()}
              disabled={busy !== null || driveAvailable || detail.local_state !== 'READY'}
              title={driveDisabled ? 'Google Drive is not configured on this hub' : undefined}
            >
              {busy === 'replicate' ? <Spinner label="Queueing…" /> : driveAvailable ? 'Verified in Drive' : 'Replicate to Drive'}
            </button>
            <button type="button" className="btn btn-ghost" onClick={() => void load()} disabled={loading}>
              {loading ? <Spinner /> : 'Refresh'}
            </button>
          </>
        }
      />

      <div className="badge-row">
        <span className="chip chip-source">{detail.source_app}</span>
        <span className="chip mono">{detail.asset_type}</span>
        <Badge tone={summaryStateTone(detail.summary_state)}>{summaryStateLabel(detail.summary_state)}</Badge>
        <Badge tone={localStateTone(detail.local_state)}>Local: {detail.local_state}</Badge>
        <Badge tone={remoteStateTone(detail.remote_state)}>Drive: {humanLabel(detail.remote_state)}</Badge>
      </div>

      {notice ? (
        <Notice tone={notice.tone} title={notice.title}>
          {notice.text}
        </Notice>
      ) : null}
      {loadError ? <ErrorBanner message={loadError} onRetry={() => void load()} /> : null}

      <div className="detail-layout">
        <div className="stack">
          <section className="panel">
            <div className="panel-head">
              <h2>Preview</h2>
              <span className="muted small">
                {detail.mime_type} · {formatBytes(detail.size_bytes)}
              </span>
            </div>
            <ContentPreview asset={detail} />
          </section>

          <section className="panel">
            <div className="panel-head">
              <h2>Source metadata</h2>
              <span className="muted small">As supplied by {detail.source_app}</span>
            </div>
            {metaEntries.length === 0 ? (
              <p className="muted">The producer did not supply any metadata fields.</p>
            ) : (
              <div className="table-scroll">
                <table className="data-table meta-table">
                  <tbody>
                    {metaEntries.map(([key, value]) => (
                      <tr key={key}>
                        <th scope="row" className="mono">
                          {key}
                        </th>
                        <td>
                          {value !== null && typeof value === 'object' ? (
                            <pre className="meta-pre">{formatMetaValue(value)}</pre>
                          ) : (
                            <span className={typeof value === 'string' ? '' : 'mono'}>{formatMetaValue(value)}</span>
                          )}
                        </td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
            <p className="muted small-note">
              Domain fields such as camera, class, confidence or track IDs are recorded as source-provided facts. LDH stores them as supplied and does
              not independently verify sensor or model claims.
            </p>
          </section>

          <section className="panel">
            <h2>Tags</h2>
            {detail.tags.length === 0 ? (
              <p className="muted">No tags assigned.</p>
            ) : (
              <div className="tag-list">
                {detail.tags.map((tag) => (
                  <Link key={tag} to={`/assets?tag=${encodeURIComponent(tag)}`} className="chip chip-tag">
                    {tag}
                  </Link>
                ))}
              </div>
            )}
          </section>
        </div>

        <div className="stack">
          <section className="panel">
            <h2>Integrity &amp; availability</h2>
            <dl className="kv-list">
              <div>
                <dt>Local copy</dt>
                <dd>
                  <Badge tone={localAvailable ? 'ok' : localStateTone(detail.local_state)}>
                    {localAvailable ? 'Available' : detail.local_state}
                  </Badge>
                </dd>
              </div>
              <div>
                <dt>Google Drive copy</dt>
                <dd>
                  <Badge tone={driveAvailable ? 'ok' : remoteStateTone(detail.remote_state)}>
                    {driveAvailable ? 'Verified' : humanLabel(detail.remote_state)}
                  </Badge>
                </dd>
              </div>
              <div>
                <dt>SHA-256</dt>
                <dd>
                  <code className="hash-block">{detail.sha256}</code>
                  <CopyButton text={detail.sha256} label="Copy SHA-256" />
                </dd>
              </div>
              <div>
                <dt>Local verified at</dt>
                <dd>{formatDateTime(detail.integrity.local_verified_at)}</dd>
              </div>
              <div>
                <dt>Drive verified at</dt>
                <dd>{formatDateTime(detail.integrity.remote_verified_at)}</dd>
              </div>
              <div>
                <dt>Expected size</dt>
                <dd>{detail.size_bytes.toLocaleString()} bytes</dd>
              </div>
            </dl>
            {lastVerify ? (
              <div className="verify-result">
                <h3>Last verification</h3>
                <dl className="kv-list kv-list-compact">
                  <div>
                    <dt>Result</dt>
                    <dd>
                      <Badge tone={localStateTone(lastVerify.state)}>{lastVerify.state}</Badge>
                    </dd>
                  </div>
                  <div>
                    <dt>Expected SHA-256</dt>
                    <dd className="mono small">{shortId(lastVerify.expected_sha256, 24)}</dd>
                  </div>
                  <div>
                    <dt>Actual SHA-256</dt>
                    <dd className="mono small">{lastVerify.actual_sha256 ? shortId(lastVerify.actual_sha256, 24) : '—'}</dd>
                  </div>
                  <div>
                    <dt>Actual size</dt>
                    <dd>{lastVerify.actual_size_bytes !== null ? `${lastVerify.actual_size_bytes.toLocaleString()} bytes` : '—'}</dd>
                  </div>
                </dl>
              </div>
            ) : null}
            {!driveAvailable ? (
              <p className="muted small-note">
                {driveDisabled
                  ? 'Google Drive replication is disabled on this hub; the local copy is the authoritative store in v1.'
                  : 'Local deletion is disabled in v1: verifying or replicating an asset never removes the local object.'}
              </p>
            ) : null}
          </section>

          <section className="panel">
            <h2>Provenance</h2>
            <dl className="kv-list">
              <div>
                <dt>Asset ID</dt>
                <dd className="break-all">
                  <span className="mono">{detail.asset_id}</span>
                </dd>
              </div>
              <div>
                <dt>Source app</dt>
                <dd>{detail.source_app}</dd>
              </div>
              <div>
                <dt>Source asset ID</dt>
                <dd className="mono break-all">{detail.source_asset_id}</dd>
              </div>
              <div>
                <dt>Source record ID</dt>
                <dd className="mono break-all">{detail.source_record_id ?? '—'}</dd>
              </div>
              <div>
                <dt>Source URL</dt>
                <dd className="break-all">
                  {sourceHref ? (
                    <a href={sourceHref} target="_blank" rel="noopener noreferrer">
                      {detail.source_url}
                    </a>
                  ) : detail.source_url ? (
                    <span className="mono">{detail.source_url}</span>
                  ) : (
                    '—'
                  )}
                </dd>
              </div>
              <div>
                <dt>Asset type</dt>
                <dd className="mono">{detail.asset_type}</dd>
              </div>
              <div>
                <dt>MIME type</dt>
                <dd className="mono">{detail.mime_type}</dd>
              </div>
              <div>
                <dt>Original filename</dt>
                <dd className="break-all">{detail.filename}</dd>
              </div>
              <div>
                <dt>Source created at</dt>
                <dd title={detail.source_created_at ?? undefined}>{formatDateTime(detail.source_created_at)}</dd>
              </div>
              <div>
                <dt>Received at</dt>
                <dd title={detail.received_at}>{formatDateTime(detail.received_at)}</dd>
              </div>
              <div>
                <dt>Catalogue created at</dt>
                <dd title={detail.created_at}>{formatDateTime(detail.created_at)}</dd>
              </div>
              <div>
                <dt>Updated at</dt>
                <dd title={detail.updated_at}>{formatDateTime(detail.updated_at)}</dd>
              </div>
            </dl>
          </section>

          <section className="panel">
            <h2>Storage locations</h2>
            {detail.locations.length === 0 ? (
              <p className="muted">No location records.</p>
            ) : (
              <div className="table-scroll">
                <table className="data-table">
                  <thead>
                    <tr>
                      <th>Provider</th>
                      <th>State</th>
                      <th className="num">Size</th>
                      <th>Verified</th>
                      <th>Last checked</th>
                    </tr>
                  </thead>
                  <tbody>
                    {detail.locations.map((loc) => (
                      <tr key={loc.provider}>
                        <td className="mono">{loc.provider}</td>
                        <td>
                          <Badge tone={loc.provider === 'local' ? localStateTone(loc.state) : remoteStateTone(loc.state)}>{loc.state}</Badge>
                          {loc.sha256 ? (
                            <div className="mono muted small" title={loc.sha256}>
                              sha256 {shortId(loc.sha256, 12)}
                            </div>
                          ) : null}
                          {loc.md5 ? (
                            <div className="mono muted small" title={loc.md5}>
                              md5 {loc.md5}
                            </div>
                          ) : null}
                        </td>
                        <td className="num">{loc.size_bytes !== null ? formatBytes(loc.size_bytes) : '—'}</td>
                        <td>{formatDateTime(loc.verified_at)}</td>
                        <td>{formatDateTime(loc.last_checked_at)}</td>
                      </tr>
                    ))}
                  </tbody>
                </table>
              </div>
            )}
            <p className="muted small-note">Provider-internal locators and host filesystem paths are never exposed by the API or rendered in this UI.</p>
          </section>
        </div>
      </div>
    </>
  );
}
