import { useCallback, useEffect, useMemo, useState } from 'react';
import { describeError, fetchText } from '../api/client';
import { formatBytes, isCsvAsset, isImageMime, isJsonAsset, isPdfMime, isPlainTextMime } from '../app/format';
import type { AssetItem } from '../types/api';
import { Notice, Spinner } from './ui';

const CSV_MAX_PREVIEW_BYTES = 2 * 1024 * 1024;
const TEXT_MAX_PREVIEW_BYTES = 1024 * 1024;
const CSV_MAX_ROWS = 200;

type PreviewKind = 'image' | 'pdf' | 'csv' | 'json' | 'text' | 'unsupported';

export function previewKind(asset: { mime_type: string; filename: string }): PreviewKind {
  if (isImageMime(asset.mime_type)) return 'image';
  if (isPdfMime(asset.mime_type)) return 'pdf';
  if (isCsvAsset(asset)) return 'csv';
  if (isJsonAsset(asset)) return 'json';
  if (isPlainTextMime(asset.mime_type)) return 'text';
  return 'unsupported';
}

/** RFC 4180-style CSV parser supporting quoted fields, embedded newlines and CRLF. */
export function parseCsv(text: string): string[][] {
  const rows: string[][] = [];
  let row: string[] = [];
  let field = '';
  let inQuotes = false;
  let index = 0;
  if (text.charCodeAt(0) === 0xfeff) index = 1;
  for (; index < text.length; index += 1) {
    const ch = text[index];
    if (inQuotes) {
      if (ch === '"') {
        if (text[index + 1] === '"') {
          field += '"';
          index += 1;
        } else {
          inQuotes = false;
        }
      } else {
        field += ch;
      }
    } else if (ch === '"' && field === '') {
      inQuotes = true;
    } else if (ch === ',') {
      row.push(field);
      field = '';
    } else if (ch === '\r') {
      if (text[index + 1] === '\n') index += 1;
      row.push(field);
      field = '';
      rows.push(row);
      row = [];
    } else if (ch === '\n') {
      row.push(field);
      field = '';
      rows.push(row);
      row = [];
    } else {
      field += ch;
    }
  }
  if (field !== '' || row.length > 0) {
    row.push(field);
    rows.push(row);
  }
  return rows;
}

function CsvPreview({ asset }: { asset: AssetItem }) {
  const [text, setText] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [attempt, setAttempt] = useState(0);
  const [showRaw, setShowRaw] = useState(false);
  const available = asset.availability.local || asset.availability.google_drive;
  const tooLarge = asset.size_bytes > CSV_MAX_PREVIEW_BYTES;

  useEffect(() => {
    if (!available || tooLarge) {
      setLoading(false);
      return;
    }
    let cancelled = false;
    setLoading(true);
    setError(null);
    fetchText(asset.urls.content)
      .then((value) => {
        if (!cancelled) setText(value);
      })
      .catch((err) => {
        if (!cancelled) setError(describeError(err));
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [asset.asset_id, asset.urls.content, available, tooLarge, attempt]);

  const parsed = useMemo(() => (text !== null ? parseCsv(text) : null), [text]);

  if (!available) {
    return <Notice tone="warn" title="Content unavailable.">Neither the local copy nor a verified Drive copy is currently available.</Notice>;
  }
  if (tooLarge) {
    return (
      <Notice tone="info" title="Preview skipped.">
        This CSV snapshot is {formatBytes(asset.size_bytes)} (preview limit {formatBytes(CSV_MAX_PREVIEW_BYTES)}). Download the file to inspect it locally.
      </Notice>
    );
  }
  if (loading) return <Spinner label="Loading CSV snapshot…" />;
  if (error) {
    return (
      <div className="stack-sm">
        <Notice tone="danger" title="Could not load CSV preview.">{error}</Notice>
        <button type="button" className="btn btn-small" onClick={() => setAttempt((n) => n + 1)}>
          Retry
        </button>
      </div>
    );
  }
  if (!parsed || parsed.length === 0) {
    return <Notice tone="info" title="Empty CSV snapshot.">The stored artifact contains no rows.</Notice>;
  }
  const [header, ...body] = parsed;
  const shown = body.slice(0, CSV_MAX_ROWS);
  const truncated = body.length > CSV_MAX_ROWS;

  return (
    <div className="artifact-preview">
      <div className="artifact-note">
        <strong>CSV snapshot.</strong> This is a stored artifact captured at ingestion time — not a live query of the producer database.
        {' '}
        {body.length} data row{body.length === 1 ? '' : 's'}, {header.length} column{header.length === 1 ? '' : 's'}.
      </div>
      <div className="preview-toolbar">
        <button type="button" className="btn btn-small btn-ghost" onClick={() => setShowRaw((v) => !v)}>
          {showRaw ? 'Show table' : 'Show raw text'}
        </button>
      </div>
      {showRaw ? (
        <pre className="code-block">{text}</pre>
      ) : (
        <div className="table-scroll csv-scroll">
          <table className="data-table csv-table">
            <thead>
              <tr>
                {header.map((cell, i) => (
                  <th key={i}>{cell}</th>
                ))}
              </tr>
            </thead>
            <tbody>
              {shown.map((row, r) => (
                <tr key={r}>
                  {header.map((_, c) => (
                    <td key={c} className="csv-cell">
                      {row[c] ?? ''}
                    </td>
                  ))}
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {truncated ? (
        <div className="muted small-note">Showing the first {CSV_MAX_ROWS} of {body.length} rows. Download for the complete artifact.</div>
      ) : null}
    </div>
  );
}

function JsonPreview({ asset }: { asset: AssetItem }) {
  const [text, setText] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [attempt, setAttempt] = useState(0);
  const available = asset.availability.local || asset.availability.google_drive;
  const tooLarge = asset.size_bytes > CSV_MAX_PREVIEW_BYTES;

  useEffect(() => {
    if (!available || tooLarge) {
      setLoading(false);
      return;
    }
    let cancelled = false;
    setLoading(true);
    setError(null);
    fetchText(asset.urls.content)
      .then((value) => {
        if (!cancelled) setText(value);
      })
      .catch((err) => {
        if (!cancelled) setError(describeError(err));
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [asset.asset_id, asset.urls.content, available, tooLarge, attempt]);

  const { pretty, valid } = useMemo(() => {
    if (text === null) return { pretty: '', valid: true };
    try {
      return { pretty: JSON.stringify(JSON.parse(text), null, 2), valid: true };
    } catch {
      return { pretty: text, valid: false };
    }
  }, [text]);

  if (!available) {
    return <Notice tone="warn" title="Content unavailable.">Neither the local copy nor a verified Drive copy is currently available.</Notice>;
  }
  if (tooLarge) {
    return (
      <Notice tone="info" title="Preview skipped.">
        This JSON artifact is {formatBytes(asset.size_bytes)} (preview limit {formatBytes(CSV_MAX_PREVIEW_BYTES)}). Download the file to inspect it locally.
      </Notice>
    );
  }
  if (loading) return <Spinner label="Loading JSON artifact…" />;
  if (error) {
    return (
      <div className="stack-sm">
        <Notice tone="danger" title="Could not load JSON preview.">{error}</Notice>
        <button type="button" className="btn btn-small" onClick={() => setAttempt((n) => n + 1)}>
          Retry
        </button>
      </div>
    );
  }
  return (
    <div className="artifact-preview">
      <div className="artifact-note">
        <strong>JSON artifact.</strong> Stored snapshot captured at ingestion time.
      </div>
      {!valid ? <Notice tone="warn" title="Not valid JSON.">Showing raw stored text.</Notice> : null}
      <pre className="code-block">{pretty}</pre>
    </div>
  );
}

function TextPreview({ asset }: { asset: AssetItem }) {
  const [text, setText] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);
  const [attempt, setAttempt] = useState(0);
  const available = asset.availability.local || asset.availability.google_drive;
  const tooLarge = asset.size_bytes > TEXT_MAX_PREVIEW_BYTES;

  useEffect(() => {
    if (!available || tooLarge) {
      setLoading(false);
      return;
    }
    let cancelled = false;
    setLoading(true);
    setError(null);
    fetchText(asset.urls.content)
      .then((value) => {
        if (!cancelled) setText(value);
      })
      .catch((err) => {
        if (!cancelled) setError(describeError(err));
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [asset.asset_id, asset.urls.content, available, tooLarge, attempt]);

  if (!available) {
    return <Notice tone="warn" title="Content unavailable.">Neither the local copy nor a verified Drive copy is currently available.</Notice>;
  }
  if (tooLarge) {
    return (
      <Notice tone="info" title="Preview skipped.">
        This text artifact is {formatBytes(asset.size_bytes)} (preview limit {formatBytes(TEXT_MAX_PREVIEW_BYTES)}). Download the file to inspect it locally.
      </Notice>
    );
  }
  if (loading) return <Spinner label="Loading text…" />;
  if (error) {
    return (
      <div className="stack-sm">
        <Notice tone="danger" title="Could not load text preview.">{error}</Notice>
        <button type="button" className="btn btn-small" onClick={() => setAttempt((n) => n + 1)}>
          Retry
        </button>
      </div>
    );
  }
  return <pre className="code-block">{text}</pre>;
}

export function ContentPreview({ asset }: { asset: AssetItem }) {
  const kind = previewKind(asset);
  const available = asset.availability.local || asset.availability.google_drive;
  const [imageError, setImageError] = useState(false);
  const [retryKey, setRetryKey] = useState(0);
  const retry = useCallback(() => {
    setImageError(false);
    setRetryKey((n) => n + 1);
  }, []);

  if (kind === 'image') {
    if (!available) {
      return <Notice tone="warn" title="Content unavailable.">The local copy is {asset.local_state} and no verified Drive copy exists yet.</Notice>;
    }
    if (imageError) {
      return (
        <div className="stack-sm">
          <Notice tone="danger" title="Preview failed to load.">
            The asset may be remote-only and the Drive provider is currently unreachable.
          </Notice>
          <button type="button" className="btn btn-small" onClick={retry}>
            Retry preview
          </button>
        </div>
      );
    }
    return (
      <div className="image-stage">
        <img
          key={retryKey}
          src={`${asset.urls.content}${retryKey > 0 ? `?_r=${retryKey}` : ''}`}
          alt={asset.filename}
          onError={() => setImageError(true)}
        />
      </div>
    );
  }
  if (kind === 'pdf') {
    if (!available) {
      return <Notice tone="warn" title="Content unavailable.">Neither the local copy nor a verified Drive copy is currently available.</Notice>;
    }
    return (
      <div className="pdf-stage">
        <iframe title={`PDF preview: ${asset.filename}`} src={asset.urls.content} />
      </div>
    );
  }
  if (kind === 'csv') return <CsvPreview asset={asset} />;
  if (kind === 'json') return <JsonPreview asset={asset} />;
  if (kind === 'text') return <TextPreview asset={asset} />;
  return (
    <div className="unsupported-preview">
      <div className="unsupported-glyph" aria-hidden="true">⤓</div>
      <h3>Preview is disabled for this file type</h3>
      <p className="muted">
        <span className="mono">{asset.mime_type}</span> is not rendered in the browser for safety. Use Download to open it with a local application.
      </p>
    </div>
  );
}
