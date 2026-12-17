// TypeScript mirrors of the Local Data Hub REST API payloads (contract v1).
// Keep these in sync with backend/ldh/services and backend/ldh/api.

export interface ApiErrorEnvelope {
  error: {
    code: string;
    message: string;
    retryable: boolean;
    details?: unknown;
  };
}

export interface User {
  id: string;
  username: string;
}

export interface LoginResponse {
  user: User;
  csrf_token: string;
  expires_at: string;
}

export interface MeResponse extends LoginResponse {
  session_id?: string;
}

export interface BootstrapStatus {
  bootstrap_required: boolean;
}

export interface LivenessResponse {
  status: string;
  service: string;
  time: string;
}

export interface ThumbnailInfo {
  state: string;
  available: boolean;
  url: string;
}

export interface AssetUrls {
  detail: string;
  content: string;
  download: string;
  thumbnail: string;
}

export interface AssetAvailability {
  local: boolean;
  google_drive: boolean;
}

export interface AssetItem {
  asset_id: string;
  source_app: string;
  source_asset_id: string;
  asset_type: string;
  filename: string;
  mime_type: string;
  size_bytes: number;
  sha256: string;
  tags: string[];
  created_at: string;
  received_at: string;
  availability: AssetAvailability;
  local_state: string;
  remote_state: string;
  summary_state: string;
  thumbnail: ThumbnailInfo;
  urls: AssetUrls;
}

export interface AssetLocation {
  provider: string;
  state: string;
  size_bytes: number | null;
  sha256: string | null;
  md5: string | null;
  verified_at: string | null;
  last_checked_at: string | null;
  updated_at: string | null;
}

export interface AssetDetail extends AssetItem {
  source_record_id: string | null;
  source_url: string | null;
  source_created_at: string | null;
  metadata: Record<string, unknown>;
  updated_at: string;
  integrity: {
    sha256: string;
    local_verified_at: string | null;
    remote_verified_at: string | null;
  };
  locations: AssetLocation[];
}

export interface Page<T> {
  items: T[];
  page: number;
  limit: number;
  total: number;
  pages: number;
  has_next: boolean;
}

export interface AssetFilters {
  page?: number;
  limit?: number;
  source_app?: string;
  asset_type?: string;
  tag?: string;
  q?: string;
  mime_type?: string;
  mime_family?: string;
  local_state?: string;
  remote_state?: string;
  summary?: string;
  created_from?: string;
  created_to?: string;
  sort?: 'newest' | 'oldest';
}

export interface VerifyResult {
  asset_id: string;
  state: string;
  previous_state: string;
  expected_sha256: string;
  actual_sha256: string | null;
  expected_size_bytes: number;
  actual_size_bytes: number | null;
  checked_at: string;
}

export interface ReplicateResult {
  queued: boolean;
  remote_state: string;
  asset_id: string;
  job_id?: string;
}

export interface Credential {
  id: string;
  key_prefix: string;
  label: string;
  scopes: string;
  created_at: string;
  revoked_at: string | null;
  last_used_at: string | null;
}

export interface CredentialCreateResponse {
  credential: Credential;
  api_key: string;
  warning: string;
}

export interface Source {
  id: string;
  slug: string;
  display_name: string;
  description: string;
  enabled: boolean;
  created_at: string;
  updated_at: string;
  disabled_at: string | null;
}

export interface SourceListItem extends Source {
  asset_count: number;
  last_ingestion_at: string | null;
  credentials: Credential[];
  active_credentials: number;
}

export interface SourceListResponse {
  items: SourceListItem[];
}

export interface Job {
  job_id: string;
  job_type: string;
  asset_id: string | null;
  payload: Record<string, unknown>;
  state: string;
  attempts: number;
  max_attempts: number;
  priority: number;
  available_at: string;
  lease_owner: string | null;
  lease_expires_at: string | null;
  last_error: string | null;
  result: unknown;
  created_at: string;
  updated_at: string;
  finished_at: string | null;
  asset_filename: string | null;
  asset_type: string | null;
  source_app: string | null;
}

export interface AuditEvent {
  id: number;
  occurred_at: string;
  event_type: string;
  actor_type: string;
  actor_id: string | null;
  asset_id: string | null;
  source_app_id: string | null;
  ip: string | null;
  details: Record<string, unknown>;
}

export interface AuditListResponse {
  items: AuditEvent[];
  next_before_id: number | null;
}

export interface WorkerHeartbeat {
  name: string;
  present: boolean;
  stale: boolean;
  last_seen: string | null;
  age_seconds: number | null;
  worker_id?: string | null;
  pid?: number | null;
}

export interface WorkerCheck extends WorkerHeartbeat {
  required: boolean;
  ok: boolean;
}

export interface DiskInfo {
  total_bytes: number | null;
  used_bytes: number | null;
  free_bytes: number | null;
  min_free_bytes: number;
  low_space: boolean;
}

export interface CacheInfo {
  count: number;
  bytes: number;
  limit_bytes: number;
}

export interface QueueCounts {
  PENDING: number;
  LEASED: number;
  DONE: number;
  FAILED: number;
  CANCELLED: number;
  total: number;
  failed_by_type: Record<string, number>;
  drive_backlog: number;
}

export interface BackupSummary {
  count: number;
  latest: {
    backup_name: string;
    created_at: string | null;
    assets_count: number | null;
    objects_count: number | null;
    missing_objects: number | null;
  } | null;
}

export interface StorageStatus {
  local: {
    assets: number;
    asset_bytes: number;
    objects: { count: number; bytes: number };
    by_state: Record<string, number>;
    staging: { count: number; bytes: number };
    cache: {
      thumbnails: CacheInfo;
      remote_media: CacheInfo;
    };
    disk: DiskInfo;
  };
  remote: {
    drive_enabled: boolean;
    drive_configured: boolean;
    drive_root_folder_configured: boolean;
    by_state: Record<string, number>;
    verified: number;
  };
  queue: QueueCounts;
  workers: Record<string, WorkerHeartbeat>;
  backups: BackupSummary;
}

export interface OverviewTotals {
  assets: number;
  asset_bytes: number;
  object_bytes: number;
  sources: number;
  local_ready: number;
  remote_verified: number;
  attention_required: number;
}

export interface OverviewSource {
  slug: string;
  display_name: string;
  enabled: boolean;
  asset_count: number;
  last_ingestion_at: string | null;
}

export interface OverviewType {
  asset_type: string;
  count: number;
  bytes: number;
}

export interface OverviewResponse {
  totals: OverviewTotals;
  sources: OverviewSource[];
  asset_types: OverviewType[];
  recent_assets: AssetItem[];
  storage: StorageStatus;
  time: string;
}

export interface ReadinessResponse {
  status: 'ok' | 'degraded' | 'unavailable' | string;
  checks: {
    database: { ok: boolean; schema_version?: number; error?: string };
    object_store: { ok: boolean };
    disk: { ok: boolean; free_bytes: number | null; min_free_bytes: number };
    workers: Record<string, WorkerCheck>;
  };
  time: string;
}
