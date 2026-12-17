export function formatBytes(value: number | null | undefined): string {
  if (value === null || value === undefined || !Number.isFinite(value)) return '—';
  if (value < 1024) return `${value} B`;
  const units = ['KiB', 'MiB', 'GiB', 'TiB', 'PiB'];
  let scaled = value / 1024;
  let index = 0;
  while (scaled >= 1024 && index < units.length - 1) {
    scaled /= 1024;
    index += 1;
  }
  return `${scaled >= 100 ? scaled.toFixed(0) : scaled >= 10 ? scaled.toFixed(1) : scaled.toFixed(2)} ${units[index]}`;
}

export function formatDateTime(value: string | null | undefined): string {
  if (!value) return '—';
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return date.toLocaleString(undefined, {
    year: 'numeric',
    month: 'short',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
    second: '2-digit',
  });
}

export function formatDate(value: string | null | undefined): string {
  if (!value) return '—';
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return date.toLocaleDateString(undefined, { year: 'numeric', month: 'short', day: '2-digit' });
}

export function formatAge(seconds: number | null | undefined): string {
  if (seconds === null || seconds === undefined) return '—';
  const s = Math.max(0, Math.round(seconds));
  if (s < 60) return `${s}s ago`;
  if (s < 3600) return `${Math.floor(s / 60)}m ${s % 60}s ago`;
  if (s < 86400) return `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m ago`;
  return `${Math.floor(s / 86400)}d ago`;
}

export function shortId(value: string, length = 12): string {
  if (value.length <= length) return value;
  return `${value.slice(0, length)}…`;
}

export function percent(part: number | null | undefined, total: number | null | undefined): number {
  if (part === null || part === undefined || !total || total <= 0) return 0;
  return Math.max(0, Math.min(100, (part / total) * 100));
}

export function humanLabel(value: string): string {
  return value
    .toLowerCase()
    .split('_')
    .map((piece) => piece.charAt(0).toUpperCase() + piece.slice(1))
    .join(' ');
}

export function formatDuration(seconds: number | null): string {
  if (seconds === null) return '—';
  return `${seconds}s`;
}

export function isCsvAsset(asset: { mime_type: string; filename: string }): boolean {
  const mime = asset.mime_type.split(';')[0].trim().toLowerCase();
  return (
    ['text/csv', 'application/csv', 'text/x-csv', 'application/vnd.ms-excel'].includes(mime) ||
    asset.filename.toLowerCase().endsWith('.csv')
  );
}

export function isJsonAsset(asset: { mime_type: string; filename: string }): boolean {
  const mime = asset.mime_type.split(';')[0].trim().toLowerCase();
  return (
    ['application/json', 'text/json', 'application/x-json'].includes(mime) ||
    asset.filename.toLowerCase().endsWith('.json')
  );
}

export function isImageMime(mime: string): boolean {
  return ['image/jpeg', 'image/png', 'image/webp', 'image/gif', 'image/bmp', 'image/tiff'].includes(
    mime.split(';')[0].trim().toLowerCase(),
  );
}

export function isPdfMime(mime: string): boolean {
  return mime.split(';')[0].trim().toLowerCase() === 'application/pdf';
}

export function isPlainTextMime(mime: string): boolean {
  const base = mime.split(';')[0].trim().toLowerCase();
  return base === 'text/plain';
}

export type Tone = 'ok' | 'warn' | 'danger' | 'info' | 'neutral' | 'accent';

export function localStateTone(state: string): Tone {
  if (state === 'READY') return 'ok';
  if (state === 'MISSING') return 'warn';
  if (state === 'CORRUPT') return 'danger';
  return 'neutral';
}

export function remoteStateTone(state: string): Tone {
  if (state === 'VERIFIED') return 'ok';
  if (state === 'FAILED' || state === 'CORRUPT') return 'danger';
  if (state === 'MISSING') return 'warn';
  if (state === 'PENDING' || state === 'UPLOADING' || state === 'RETRY_WAIT') return 'info';
  return 'neutral';
}

export function summaryStateTone(state: string): Tone {
  if (state === 'LOCAL_AND_REMOTE') return 'ok';
  if (state === 'LOCAL_ONLY' || state === 'REMOTE_ONLY') return 'info';
  if (state === 'ATTENTION_REQUIRED') return 'danger';
  return 'neutral';
}

export function summaryStateLabel(state: string): string {
  switch (state) {
    case 'LOCAL_AND_REMOTE':
      return 'Local + Drive';
    case 'LOCAL_ONLY':
      return 'Local only';
    case 'REMOTE_ONLY':
      return 'Drive only';
    case 'ATTENTION_REQUIRED':
      return 'Attention required';
    default:
      return humanLabel(state);
  }
}

export function jobStateTone(state: string): Tone {
  if (state === 'DONE') return 'ok';
  if (state === 'FAILED') return 'danger';
  if (state === 'CANCELLED') return 'neutral';
  if (state === 'LEASED') return 'accent';
  return 'info';
}

export function readinessTone(status: string): Tone {
  if (status === 'ok') return 'ok';
  if (status === 'degraded') return 'warn';
  if (status === 'unavailable') return 'danger';
  return 'neutral';
}

/** Pretty-print any metadata value for table/preview display. */
export function formatMetaValue(value: unknown): string {
  if (value === null) return 'null';
  if (value === undefined) return '—';
  if (typeof value === 'string') return value;
  if (typeof value === 'number' || typeof value === 'boolean') return String(value);
  try {
    return JSON.stringify(value, null, 2);
  } catch {
    return String(value);
  }
}
