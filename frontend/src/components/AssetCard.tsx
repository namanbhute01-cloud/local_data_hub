import { useState } from 'react';
import { Link } from '../app/router';
import { formatBytes, formatDate, shortId, summaryStateLabel, summaryStateTone } from '../app/format';
import type { AssetItem } from '../types/api';
import { Badge } from './ui';

function FileGlyph({ mime, filename }: { mime: string; filename: string }) {
  const base = mime.split(';')[0].trim().toLowerCase();
  const ext = filename.includes('.') ? filename.split('.').pop()?.slice(0, 4).toUpperCase() : '';
  const label = base.startsWith('image/')
    ? 'IMG'
    : base === 'application/pdf'
      ? 'PDF'
      : base.includes('csv')
        ? 'CSV'
        : base.includes('json')
          ? 'JSON'
          : ext || 'FILE';
  return (
    <div className="asset-glyph" aria-hidden="true">
      <svg viewBox="0 0 48 48" width="44" height="44" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round">
        <path d="M13 6h15l9 9v27a3 3 0 0 1-3 3H13a3 3 0 0 1-3-3V9a3 3 0 0 1 3-3z" />
        <path d="M28 6v9h9" />
      </svg>
      <span>{label}</span>
    </div>
  );
}

export function AssetThumbnail({ asset, lazy = true }: { asset: AssetItem; lazy?: boolean }) {
  const [failed, setFailed] = useState(false);
  if (asset.thumbnail.available && !failed) {
    return (
      <img
        className="asset-thumb"
        src={asset.thumbnail.url}
        alt=""
        loading={lazy ? 'lazy' : 'eager'}
        decoding="async"
        onError={() => setFailed(true)}
      />
    );
  }
  return <FileGlyph mime={asset.mime_type} filename={asset.filename} />;
}

export function AssetCard({ asset }: { asset: AssetItem }) {
  return (
    <Link to={`/assets/${asset.asset_id}`} className="asset-card" aria-label={`Open ${asset.filename}`}>
      <div className="asset-card-media">
        <AssetThumbnail asset={asset} />
      </div>
      <div className="asset-card-body">
        <div className="asset-card-title" title={asset.filename}>
          {asset.filename}
        </div>
        <div className="asset-card-meta">
          <span className="chip chip-source">{asset.source_app}</span>
          <span className="mono muted" title={asset.asset_type}>
            {asset.asset_type}
          </span>
        </div>
        <div className="asset-card-sub mono" title={asset.source_asset_id}>
          {shortId(asset.source_asset_id, 26)}
        </div>
        <div className="asset-card-foot">
          <span className="muted">
            {formatBytes(asset.size_bytes)} · {formatDate(asset.created_at)}
          </span>
          <Badge tone={summaryStateTone(asset.summary_state)}>{summaryStateLabel(asset.summary_state)}</Badge>
        </div>
      </div>
    </Link>
  );
}
