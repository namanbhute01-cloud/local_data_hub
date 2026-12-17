import { FormEvent, useCallback, useEffect, useState } from 'react';
import { api, describeError } from '../api/client';
import { formatDateTime } from '../app/format';
import { PageHeader } from '../components/Layout';
import { Badge, CopyButton, EmptyState, ErrorBanner, LoadingPanel, Modal, Notice, Spinner } from '../components/ui';
import type { Credential, CredentialCreateResponse, SourceListItem } from '../types/api';

interface NewKeyState {
  source: SourceListItem;
  label: string;
  busy: boolean;
  error: string | null;
  result: CredentialCreateResponse | null;
}

export function SourcesPage() {
  const [sources, setSources] = useState<SourceListItem[] | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);
  const [notice, setNotice] = useState<string | null>(null);
  const [busySourceId, setBusySourceId] = useState<string | null>(null);

  const [creating, setCreating] = useState(false);
  const [createBusy, setCreateBusy] = useState(false);
  const [createError, setCreateError] = useState<string | null>(null);
  const [slug, setSlug] = useState('');
  const [displayName, setDisplayName] = useState('');
  const [description, setDescription] = useState('');

  const [newKey, setNewKey] = useState<NewKeyState | null>(null);
  const [revokeTarget, setRevokeTarget] = useState<{ source: SourceListItem; credential: Credential } | null>(null);
  const [revokeBusy, setRevokeBusy] = useState(false);
  const [revokeError, setRevokeError] = useState<string | null>(null);

  const load = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      setSources(await api.listSources());
    } catch (err) {
      setError(describeError(err));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const onCreateSource = async (event: FormEvent) => {
    event.preventDefault();
    if (createBusy) return;
    setCreateBusy(true);
    setCreateError(null);
    try {
      const response = await api.createSource({ slug: slug.trim(), display_name: displayName.trim(), description: description.trim() });
      setCreating(false);
      setSlug('');
      setDisplayName('');
      setDescription('');
      setNotice(`Source application “${response.source.display_name}” registered. Create an API key to let it ingest assets.`);
      await load();
    } catch (err) {
      setCreateError(describeError(err));
    } finally {
      setCreateBusy(false);
    }
  };

  const toggleEnabled = async (source: SourceListItem) => {
    setBusySourceId(source.id);
    setError(null);
    try {
      await api.setSourceEnabled(source.id, !source.enabled);
      setNotice(source.enabled ? `Disabled “${source.display_name}”. Existing assets were not deleted and remain readable.` : `Enabled “${source.display_name}”.`);
      await load();
    } catch (err) {
      setError(describeError(err));
    } finally {
      setBusySourceId(null);
    }
  };

  const closeNewKey = () => {
    setNewKey(null);
  };

  const onCreateKey = async (event: FormEvent) => {
    event.preventDefault();
    if (!newKey || newKey.busy) return;
    setNewKey({ ...newKey, busy: true, error: null });
    try {
      const result = await api.createCredential(newKey.source.id, newKey.label.trim());
      setNewKey({ ...newKey, busy: false, result });
      await load();
    } catch (err) {
      setNewKey({ ...newKey, busy: false, error: describeError(err) });
    }
  };

  const onRevoke = async () => {
    if (!revokeTarget || revokeBusy) return;
    setRevokeBusy(true);
    setRevokeError(null);
    try {
      await api.revokeCredential(revokeTarget.source.id, revokeTarget.credential.id);
      const prefix = revokeTarget.credential.key_prefix;
      setRevokeTarget(null);
      setNotice(`Revoked API key ldh_${prefix}_…. Requests using it now fail with 401 api_key_revoked.`);
      await load();
    } catch (err) {
      setRevokeError(describeError(err));
    } finally {
      setRevokeBusy(false);
    }
  };

  return (
    <>
      <PageHeader
        title="Source applications"
        subtitle="Producer apps allowed to submit assets through the ingestion API. Keys are scoped to their own source app."
        actions={
          <>
            <button type="button" className="btn btn-primary" onClick={() => { setCreateError(null); setCreating(true); }}>
              Register source app
            </button>
            <button type="button" className="btn" onClick={() => void load()} disabled={loading}>
              Refresh
            </button>
          </>
        }
      />

      {notice ? <Notice tone="ok">{notice}</Notice> : null}
      {error ? <ErrorBanner message={error} onRetry={() => void load()} /> : null}
      {loading && !sources ? <LoadingPanel label="Loading sources…" /> : null}

      {sources && sources.length === 0 ? (
        <div className="panel">
          <EmptyState
            title="No source applications registered"
            action={
              <button type="button" className="btn btn-primary" onClick={() => setCreating(true)}>
                Register source app
              </button>
            }
          >
            Register a producer app, then issue an API key. Producers never share keys and each key can only ingest for its registered source.
          </EmptyState>
        </div>
      ) : null}

      {sources && sources.length > 0 ? (
        <div className="stack">
          {sources.map((source) => (
            <section key={source.id} className={`panel source-panel ${!source.enabled ? 'source-disabled' : ''}`}>
              <div className="source-head">
                <div>
                  <div className="source-title">
                    <h2>{source.display_name}</h2>
                    <span className="chip chip-source mono">{source.slug}</span>
                    <Badge tone={source.enabled ? 'ok' : 'neutral'}>{source.enabled ? 'Enabled' : 'Disabled'}</Badge>
                  </div>
                  {source.description ? <p className="source-desc">{source.description}</p> : <p className="source-desc muted">No description.</p>}
                  <div className="source-stats">
                    <span>
                      <strong>{source.asset_count.toLocaleString()}</strong> assets
                    </span>
                    <span>
                      Last ingestion: <strong>{source.last_ingestion_at ? formatDateTime(source.last_ingestion_at) : 'Never'}</strong>
                    </span>
                    <span>
                      Active keys: <strong>{source.active_credentials}</strong>
                    </span>
                    <span>
                      Source ID: <span className="mono">{source.id}</span>
                    </span>
                  </div>
                </div>
                <div className="source-actions">
                  <button
                    type="button"
                    className="btn btn-primary"
                    onClick={() => setNewKey({ source, label: '', busy: false, error: null, result: null })}
                    disabled={!source.enabled}
                    title={!source.enabled ? 'Enable the source before issuing keys' : undefined}
                  >
                    New API key
                  </button>
                  <button
                    type="button"
                    className="btn"
                    onClick={() => void toggleEnabled(source)}
                    disabled={busySourceId === source.id}
                  >
                    {busySourceId === source.id ? <Spinner /> : source.enabled ? 'Disable' : 'Enable'}
                  </button>
                </div>
              </div>

              <div className="table-scroll">
                <table className="data-table">
                  <thead>
                    <tr>
                      <th>Key prefix</th>
                      <th>Label</th>
                      <th>Scopes</th>
                      <th>Created</th>
                      <th>Last used</th>
                      <th>Status</th>
                      <th />
                    </tr>
                  </thead>
                  <tbody>
                    {source.credentials.length === 0 ? (
                      <tr>
                        <td colSpan={7} className="muted">
                          No API keys issued for this source.
                        </td>
                      </tr>
                    ) : (
                      source.credentials.map((credential) => (
                        <tr key={credential.id}>
                          <td className="mono">ldh_{credential.key_prefix}_…</td>
                          <td>{credential.label || <span className="muted">—</span>}</td>
                          <td className="mono small">{credential.scopes}</td>
                          <td>{formatDateTime(credential.created_at)}</td>
                          <td>{credential.last_used_at ? formatDateTime(credential.last_used_at) : <span className="muted">Never</span>}</td>
                          <td>
                            {credential.revoked_at ? (
                              <Badge tone="danger" title={`Revoked ${credential.revoked_at}`}>
                                Revoked
                              </Badge>
                            ) : (
                              <Badge tone="ok">Active</Badge>
                            )}
                          </td>
                          <td className="cell-actions">
                            {credential.revoked_at ? null : (
                              <button
                                type="button"
                                className="btn btn-small btn-danger-ghost"
                                onClick={() => {
                                  setRevokeError(null);
                                  setRevokeTarget({ source, credential });
                                }}
                              >
                                Revoke
                              </button>
                            )}
                          </td>
                        </tr>
                      ))
                    )}
                  </tbody>
                </table>
              </div>
            </section>
          ))}
        </div>
      ) : null}

      <Notice tone="info" title="Key handling.">
        API keys are shown once at creation; the hub stores only a SHA-256 hash. If a source is disabled its keys stop working immediately, but its
        existing assets are kept and remain readable. Deleting assets or sources is not supported in v1.
      </Notice>

      {creating ? (
        <Modal
          title="Register source application"
          onClose={() => { if (!createBusy) setCreating(false); }}
          footer={
            <>
              <button type="button" className="btn btn-ghost" onClick={() => setCreating(false)} disabled={createBusy}>
                Cancel
              </button>
              <button type="submit" form="create-source-form" className="btn btn-primary" disabled={createBusy}>
                {createBusy ? <Spinner label="Registering…" /> : 'Register source'}
              </button>
            </>
          }
        >
          {createError ? <ErrorBanner message={createError} /> : null}
          <form id="create-source-form" className="form-stack" onSubmit={onCreateSource}>
            <label className="field">
              <span>Slug</span>
              <input
                type="text"
                value={slug}
                onChange={(e) => setSlug(e.target.value)}
                placeholder="e.g. ingrav"
                pattern="[a-z0-9][a-z0-9_-]{1,62}"
                required
                autoFocus
                maxLength={63}
              />
              <small className="field-hint">Lowercase letters, digits, underscore and hyphen; 2–63 chars. Used as the source_app identifier in manifests.</small>
            </label>
            <label className="field">
              <span>Display name</span>
              <input type="text" value={displayName} onChange={(e) => setDisplayName(e.target.value)} placeholder="e.g. INGRAV" required maxLength={120} />
            </label>
            <label className="field">
              <span>Description</span>
              <textarea value={description} onChange={(e) => setDescription(e.target.value)} rows={3} maxLength={500} placeholder="What this producer submits" />
            </label>
          </form>
        </Modal>
      ) : null}

      {newKey ? (
        <Modal
          title={newKey.result ? 'API key created' : `New API key for ${newKey.source.display_name}`}
          onClose={closeNewKey}
          footer={
            newKey.result ? (
              <button type="button" className="btn btn-primary" onClick={closeNewKey}>
                I have stored this key
              </button>
            ) : (
              <>
                <button type="button" className="btn btn-ghost" onClick={closeNewKey} disabled={newKey.busy}>
                  Cancel
                </button>
                <button type="submit" form="new-key-form" className="btn btn-primary" disabled={newKey.busy}>
                  {newKey.busy ? <Spinner label="Creating…" /> : 'Create key'}
                </button>
              </>
            )
          }
        >
          {newKey.error ? <ErrorBanner message={newKey.error} /> : null}
          {newKey.result ? (
            <div className="stack">
              <Notice tone="warn" title="Store this key now.">
                {newKey.result.warning}
              </Notice>
              <div className="secret-box">
                <code>{newKey.result.api_key}</code>
                <CopyButton text={newKey.result.api_key} label="Copy key" />
              </div>
              <dl className="kv-list kv-list-compact">
                <div>
                  <dt>Key prefix</dt>
                  <dd className="mono">{newKey.result.credential.key_prefix}</dd>
                </div>
                <div>
                  <dt>Label</dt>
                  <dd>{newKey.result.credential.label || '—'}</dd>
                </div>
                <div>
                  <dt>Scopes</dt>
                  <dd className="mono">{newKey.result.credential.scopes}</dd>
                </div>
                <div>
                  <dt>Created</dt>
                  <dd>{formatDateTime(newKey.result.credential.created_at)}</dd>
                </div>
              </dl>
              <p className="muted small-note">
                This is the only time the raw key is shown. Closing this dialog discards it from the page; LDH cannot recover it later — revoke and create
                a new key if it is lost.
              </p>
            </div>
          ) : (
            <form id="new-key-form" className="form-stack" onSubmit={onCreateKey}>
              <p className="muted">
                The key will be scoped to <strong>{newKey.source.display_name}</strong> (<span className="mono">{newKey.source.slug}</span>) with the <span className="mono">ingest</span> scope only.
              </p>
              <label className="field">
                <span>Label (optional)</span>
                <input
                  type="text"
                  value={newKey.label}
                  onChange={(e) => setNewKey({ ...newKey, label: e.target.value })}
                  placeholder="e.g. ingrav-cli on host"
                  maxLength={64}
                  autoFocus
                />
              </label>
            </form>
          )}
        </Modal>
      ) : null}

      {revokeTarget ? (
        <Modal
          title="Revoke API key"
          onClose={() => { if (!revokeBusy) setRevokeTarget(null); }}
          footer={
            <>
              <button type="button" className="btn btn-ghost" onClick={() => setRevokeTarget(null)} disabled={revokeBusy}>
                Cancel
              </button>
              <button type="button" className="btn btn-danger" onClick={() => void onRevoke()} disabled={revokeBusy}>
                {revokeBusy ? <Spinner label="Revoking…" /> : 'Revoke key'}
              </button>
            </>
          }
        >
          {revokeError ? <ErrorBanner message={revokeError} /> : null}
          <p>
            Revoke key <span className="mono">ldh_{revokeTarget.credential.key_prefix}_…</span>
            {revokeTarget.credential.label ? ` (${revokeTarget.credential.label})` : ''} for <strong>{revokeTarget.source.display_name}</strong>?
          </p>
          <p className="muted">
            The producer will immediately receive <span className="mono">401 api_key_revoked</span> on new requests. Existing assets are unaffected. This
            cannot be undone; create a new key to restore ingestion.
          </p>
        </Modal>
      ) : null}
    </>
  );
}
