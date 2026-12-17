import type {
  ApiErrorEnvelope,
  AssetDetail,
  AssetFilters,
  AssetItem,
  AuditListResponse,
  BootstrapStatus,
  CredentialCreateResponse,
  Job,
  LivenessResponse,
  LoginResponse,
  MeResponse,
  OverviewResponse,
  Page,
  ReadinessResponse,
  ReplicateResult,
  SourceListItem,
  SourceListResponse,
  StorageStatus,
  VerifyResult,
} from '../types/api';

export class ApiError extends Error {
  status: number;
  code: string;
  retryable: boolean;
  details: unknown;
  retryAfter: number | null;

  constructor(
    status: number,
    code: string,
    message: string,
    options: { retryable?: boolean; details?: unknown; retryAfter?: number | null } = {},
  ) {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.code = code;
    this.retryable = Boolean(options.retryable);
    this.details = options.details;
    this.retryAfter = options.retryAfter ?? null;
  }
}

let csrfToken: string | null = null;
let unauthorizedHandler: (() => void) | null = null;

export function setCsrfToken(token: string | null): void {
  csrfToken = token;
}

export function setUnauthorizedHandler(handler: (() => void) | null): void {
  unauthorizedHandler = handler;
}

function parseRetryAfter(value: string | null): number | null {
  if (!value) return null;
  const parsed = Number(value);
  return Number.isFinite(parsed) && parsed >= 0 ? parsed : null;
}

async function toApiError(response: Response): Promise<ApiError> {
  let payload: unknown = null;
  try {
    payload = await response.json();
  } catch {
    payload = null;
  }
  const retryAfter = parseRetryAfter(response.headers.get('retry-after'));
  const envelope = payload as Partial<ApiErrorEnvelope> | null;
  if (envelope && typeof envelope === 'object' && envelope.error && typeof envelope.error === 'object') {
    const err = envelope.error;
    return new ApiError(response.status, String(err.code ?? `http_${response.status}`), String(err.message ?? 'Request failed.'), {
      retryable: err.retryable,
      details: err.details,
      retryAfter,
    });
  }
  return new ApiError(response.status, `http_${response.status}`, `Request failed (HTTP ${response.status}).`, {
    retryable: response.status >= 500,
    retryAfter,
  });
}

type QueryValue = string | number | boolean | null | undefined;

export function buildQuery(params: Record<string, QueryValue> | object): string {
  const search = new URLSearchParams();
  for (const [key, raw] of Object.entries(params as Record<string, QueryValue>)) {
    if (raw === undefined || raw === null) continue;
    const value = String(raw);
    if (value === '') continue;
    search.set(key, value);
  }
  const text = search.toString();
  return text ? `?${text}` : '';
}

interface RequestOptions {
  method?: 'GET' | 'POST' | 'PUT' | 'DELETE';
  body?: unknown;
  /** Skip the automatic unauthorized handler (used by session bootstrap). */
  silentUnauthorized?: boolean;
}

async function request<T>(path: string, options: RequestOptions = {}): Promise<T> {
  const method = options.method ?? 'GET';
  const headers: Record<string, string> = { Accept: 'application/json' };
  const init: RequestInit = {
    method,
    credentials: 'same-origin',
    headers,
    cache: 'no-store',
  };
  if (options.body !== undefined) {
    headers['Content-Type'] = 'application/json';
    init.body = JSON.stringify(options.body);
  }
  if (method !== 'GET') {
    if (!csrfToken) {
      throw new ApiError(403, 'csrf_missing', 'Your session is missing a CSRF token. Sign in again.');
    }
    headers['X-CSRF-Token'] = csrfToken;
  }
  let response: Response;
  try {
    response = await fetch(path, init);
  } catch {
    throw new ApiError(0, 'network_error', 'Could not reach the Local Data Hub API. Check that the service is running.');
  }
  if (!response.ok) {
    const error = await toApiError(response);
    if (response.status === 401 && !options.silentUnauthorized && !path.startsWith('/v1/auth/login')) {
      unauthorizedHandler?.();
    }
    throw error;
  }
  if (response.status === 204) {
    return undefined as T;
  }
  return (await response.json()) as T;
}

/** Fetch raw text (CSV/JSON/text previews) with cookie auth and structured errors. */
export async function fetchText(path: string): Promise<string> {
  let response: Response;
  try {
    response = await fetch(path, { credentials: 'same-origin', cache: 'no-store' });
  } catch {
    throw new ApiError(0, 'network_error', 'Could not reach the Local Data Hub API.');
  }
  if (!response.ok) {
    const error = await toApiError(response);
    if (response.status === 401) unauthorizedHandler?.();
    throw error;
  }
  return await response.text();
}

export function describeError(error: unknown): string {
  if (error instanceof ApiError) {
    if (error.code === 'validation_error') {
      const details = error.details as { errors?: Array<{ loc?: unknown[]; msg?: string }> } | undefined;
      const first = details?.errors?.[0];
      if (first?.msg) {
        const field = Array.isArray(first.loc) ? first.loc.filter((part) => part !== 'body').join('.') : '';
        return field ? `${first.msg} (${field})` : first.msg;
      }
    }
    if (error.status === 429) {
      const wait = error.retryAfter !== null ? ` Try again in ${Math.ceil(error.retryAfter)}s.` : ' Try again shortly.';
      return `${error.message}${wait}`;
    }
    return `${error.message} [${error.code}]`;
  }
  if (error instanceof Error) return error.message;
  return 'Unexpected error.';
}

// ---------------------------------------------------------------------------
// Auth
// ---------------------------------------------------------------------------
export const api = {
  bootstrapStatus(): Promise<BootstrapStatus> {
    return request<BootstrapStatus>('/v1/auth/bootstrap-status', { silentUnauthorized: true });
  },
  login(username: string, password: string): Promise<LoginResponse> {
    return request<LoginResponse>('/v1/auth/login', { method: 'POST', body: { username, password }, silentUnauthorized: true });
  },
  me(): Promise<MeResponse> {
    return request<MeResponse>('/v1/auth/me', { silentUnauthorized: true });
  },
  logout(): Promise<{ status: string }> {
    return request<{ status: string }>('/v1/auth/logout', { method: 'POST' });
  },

  // -------------------------------------------------------------------------
  // System / overview
  // -------------------------------------------------------------------------
  overview(): Promise<OverviewResponse> {
    return request<OverviewResponse>('/v1/overview');
  },
  storageStatus(): Promise<StorageStatus> {
    return request<StorageStatus>('/v1/storage/status');
  },
  liveness(): Promise<LivenessResponse> {
    return request<LivenessResponse>('/health/live', { silentUnauthorized: true });
  },
  /** Readiness returns 200 (ok/degraded) or 503 (unavailable) with the same JSON body. */
  async readiness(): Promise<ReadinessResponse> {
    let response: Response;
    try {
      response = await fetch('/health/ready', { credentials: 'same-origin', cache: 'no-store', headers: { Accept: 'application/json' } });
    } catch {
      throw new ApiError(0, 'network_error', 'Could not reach the Local Data Hub API.');
    }
    if (response.status === 200 || response.status === 503) {
      const payload = (await response.json()) as ReadinessResponse;
      if (payload && typeof payload === 'object' && 'checks' in payload) {
        return payload;
      }
    }
    const error = await toApiError(response);
    if (response.status === 401) unauthorizedHandler?.();
    throw error;
  },

  // -------------------------------------------------------------------------
  // Assets
  // -------------------------------------------------------------------------
  listAssets(filters: AssetFilters = {}): Promise<Page<AssetItem>> {
    return request<Page<AssetItem>>(`/v1/assets${buildQuery(filters)}`);
  },
  getAsset(assetId: string): Promise<AssetDetail> {
    return request<AssetDetail>(`/v1/assets/${encodeURIComponent(assetId)}`);
  },
  verifyAsset(assetId: string): Promise<VerifyResult> {
    return request<VerifyResult>(`/v1/assets/${encodeURIComponent(assetId)}/verify`, { method: 'POST' });
  },
  replicateAsset(assetId: string): Promise<ReplicateResult> {
    return request<ReplicateResult>(`/v1/assets/${encodeURIComponent(assetId)}/replicate`, { method: 'POST' });
  },

  // -------------------------------------------------------------------------
  // Sources and credentials
  // -------------------------------------------------------------------------
  async listSources(): Promise<SourceListItem[]> {
    const response = await request<SourceListResponse>('/v1/sources');
    return response.items;
  },
  createSource(body: { slug: string; display_name: string; description: string }): Promise<{ source: SourceListItem }> {
    return request<{ source: SourceListItem }>('/v1/sources', { method: 'POST', body });
  },
  createCredential(sourceId: string, label: string): Promise<CredentialCreateResponse> {
    return request<CredentialCreateResponse>(`/v1/sources/${encodeURIComponent(sourceId)}/credentials`, {
      method: 'POST',
      body: { label },
    });
  },
  revokeCredential(sourceId: string, credentialId: string): Promise<{ credential: unknown }> {
    return request<{ credential: unknown }>(
      `/v1/sources/${encodeURIComponent(sourceId)}/credentials/${encodeURIComponent(credentialId)}/revoke`,
      { method: 'POST' },
    );
  },
  setSourceEnabled(sourceId: string, enabled: boolean): Promise<{ source: unknown }> {
    return request<{ source: unknown }>(`/v1/sources/${encodeURIComponent(sourceId)}/${enabled ? 'enable' : 'disable'}`, {
      method: 'POST',
    });
  },

  // -------------------------------------------------------------------------
  // Jobs and audit
  // -------------------------------------------------------------------------
  listJobs(params: { state?: string; job_type?: string; asset_id?: string; page?: number; limit?: number }): Promise<Page<Job>> {
    return request<Page<Job>>(`/v1/jobs${buildQuery(params)}`);
  },
  retryJob(jobId: string): Promise<{ job: Job | null }> {
    return request<{ job: Job | null }>(`/v1/jobs/${encodeURIComponent(jobId)}/retry`, { method: 'POST' });
  },
  listAudit(params: { limit?: number; before_id?: number; event_type?: string; asset_id?: string }): Promise<AuditListResponse> {
    return request<AuditListResponse>(`/v1/audit${buildQuery(params)}`);
  },
};
