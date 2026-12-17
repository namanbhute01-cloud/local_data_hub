from __future__ import annotations

import argparse
import getpass
import json
import os
import sys
from pathlib import Path
from typing import Any

from .config import Settings
from .db.connection import connect, write_tx
from .db.migrations import init_db, schema_version
from .services import asset_catalogue, auth_service, jobs, status as status_service
from .services import backup as backup_service
from .services import ingestion as ingestion_service
from .services import sources as sources_service
from .services.errors import LDHError
from .services.object_store import ObjectStore
from .util import iso_now


def _settings(args: argparse.Namespace) -> Settings:
    overrides: dict[str, Any] = {}
    data_dir = getattr(args, "data_dir", None)
    if data_dir:
        overrides["data_dir"] = Path(data_dir)
    return Settings(**overrides)


def _emit(data: Any) -> None:
    print(json.dumps(data, indent=2, ensure_ascii=False))


def _resolve_source(conn, identifier: str) -> dict:
    row = conn.execute("SELECT * FROM source_apps WHERE slug = ? OR id = ?", (identifier, identifier)).fetchone()
    if row is None:
        raise LDHError(404, "source_not_found", f"Source application '{identifier}' was not found.")
    return dict(row)


def _read_password(args: argparse.Namespace) -> str:
    if getattr(args, "password_stdin", False):
        password = sys.stdin.readline().rstrip("\r\n")
        if not password:
            raise LDHError(422, "weak_password", "No password was provided on stdin.")
        return password
    first = getpass.getpass("Password: ")
    second = getpass.getpass("Confirm password: ")
    if first != second:
        raise LDHError(422, "password_mismatch", "Passwords do not match.")
    return first


# ---------------------------------------------------------------------------
# Commands
# ---------------------------------------------------------------------------
def cmd_init(args: argparse.Namespace) -> int:
    settings = _settings(args)
    init_db(settings)
    conn = connect(settings)
    try:
        version = schema_version(conn)
    finally:
        conn.close()
    _emit({"status": "initialized", "data_dir": str(settings.data_root), "database": str(settings.db_path), "schema_version": version})
    return 0


def cmd_create_owner(args: argparse.Namespace) -> int:
    settings = _settings(args)
    init_db(settings)
    conn = connect(settings)
    try:
        if auth_service.count_users(conn) > 0:
            raise LDHError(409, "owner_exists", "An owner account already exists. Use 'ldh set-password' to change the password.")
        password = _read_password(args)
        user = auth_service.create_owner(conn, args.username, password)
    finally:
        conn.close()
    _emit({"status": "created", "user": user})
    return 0


def cmd_set_password(args: argparse.Namespace) -> int:
    settings = _settings(args)
    init_db(settings)
    conn = connect(settings)
    try:
        password = _read_password(args)
        auth_service.set_password(conn, args.username, password)
    finally:
        conn.close()
    _emit({"status": "password_updated", "username": args.username, "sessions_revoked": True})
    return 0


def cmd_create_source(args: argparse.Namespace) -> int:
    settings = _settings(args)
    init_db(settings)
    conn = connect(settings)
    try:
        source = sources_service.create_source(conn, args.slug, args.name, args.description or "", actor_type="system", actor_id="cli")
    finally:
        conn.close()
    _emit({"status": "created", "source": source})
    return 0


def cmd_create_key(args: argparse.Namespace) -> int:
    settings = _settings(args)
    init_db(settings)
    conn = connect(settings)
    try:
        source = _resolve_source(conn, args.source)
        credential, raw_key = sources_service.create_credential(conn, source["id"], label=args.label or "", actor_type="system", actor_id="cli")
    finally:
        conn.close()
    _emit({"status": "created", "source_app": source["slug"], "credential": credential, "api_key": raw_key, "warning": "Store this key now. It is shown once and only a hash is retained by the hub."})
    return 0


def cmd_list_sources(args: argparse.Namespace) -> int:
    settings = _settings(args)
    init_db(settings)
    conn = connect(settings)
    try:
        items = sources_service.list_sources(conn)
    finally:
        conn.close()
    if args.json:
        _emit({"items": items})
        return 0
    if not items:
        print("No source applications registered.")
        return 0
    for item in items:
        state = "enabled" if item["enabled"] else "disabled"
        print(
            f"{item['slug']:<16} {item['display_name']:<28} {state:<9} assets={item['asset_count']:<6} "
            f"active_keys={item['active_credentials']} last_ingestion={item['last_ingestion_at'] or '-'}"
        )
        if args.show_keys:
            for cred in item["credentials"]:
                revoked = cred["revoked_at"] or "active"
                print(
                    f"  key {cred['id']} prefix={cred['key_prefix']} label={cred['label']!r} "
                    f"created={cred['created_at']} revoked={revoked} last_used={cred['last_used_at'] or '-'}"
                )
    return 0


def cmd_revoke_key(args: argparse.Namespace) -> int:
    settings = _settings(args)
    conn = connect(settings)
    try:
        if args.id:
            row = conn.execute("SELECT * FROM api_credentials WHERE id = ?", (args.id,)).fetchone()
        else:
            row = conn.execute("SELECT * FROM api_credentials WHERE key_prefix = ?", (args.prefix,)).fetchone()
        if row is None:
            raise LDHError(404, "credential_not_found", "API credential not found.")
        credential = sources_service.revoke_credential(conn, row["source_app_id"], row["id"], actor_type="system", actor_id="cli")
    finally:
        conn.close()
    _emit({"status": "revoked", "credential": credential})
    return 0


def cmd_set_source_enabled(args: argparse.Namespace, enabled: bool) -> int:
    settings = _settings(args)
    conn = connect(settings)
    try:
        source = _resolve_source(conn, args.source)
        updated = sources_service.set_source_enabled(conn, source["id"], enabled, actor_type="system", actor_id="cli")
    finally:
        conn.close()
    _emit({"status": "enabled" if enabled else "disabled", "source": updated})
    return 0


def cmd_verify_all(args: argparse.Namespace) -> int:
    settings = _settings(args)
    init_db(settings)
    conn = connect(settings)
    try:
        summary = asset_catalogue.verify_all_local(conn, settings, ObjectStore(settings), actor_type="system", actor_id="cli")
    finally:
        conn.close()
    _emit(summary)
    return 1 if (summary["missing"] or summary["corrupt"]) else 0


def cmd_verify_remote(args: argparse.Namespace) -> int:
    settings = _settings(args)
    init_db(settings)
    if not settings.drive_enabled:
        raise LDHError(409, "drive_not_configured", "Set LDH_DRIVE_ENABLED=true before scheduling remote verification.")
    conn = connect(settings)
    try:
        rows = conn.execute(
            "SELECT DISTINCT a.asset_id FROM assets a JOIN asset_locations l ON l.asset_id = a.asset_id "
            "WHERE l.provider = 'google_drive' ORDER BY a.asset_id"
        ).fetchall()
        now = iso_now()
        with write_tx(conn):
            for row in rows:
                jobs.enqueue(conn, "drive_verify", row["asset_id"], priority=120, max_attempts=settings.job_max_attempts, replace=True, now=now)
        _emit({"status": "queued", "jobs_queued": len(rows), "note": "The drive worker will verify each remote replica against stored size/MD5/SHA-256."})
    finally:
        conn.close()
    return 0


def cmd_expire_uploads(args: argparse.Namespace) -> int:
    settings = _settings(args)
    init_db(settings)
    conn = connect(settings)
    try:
        stats = ingestion_service.recover_stale_uploads(conn, settings)
    finally:
        conn.close()
    _emit({"status": "done", **stats})
    return 0


def cmd_backup(args: argparse.Namespace) -> int:
    settings = _settings(args)
    dest = Path(args.dest).expanduser() if args.dest else settings.backups_dir
    result = backup_service.create_backup(settings, dest, keep=args.keep)
    _emit(result)
    return 0


def cmd_restore(args: argparse.Namespace) -> int:
    settings = _settings(args)
    result = backup_service.restore_backup(args.source, settings, actor_id="cli")
    _emit(result)
    return 0


def cmd_drive_auth(args: argparse.Namespace) -> int:
    from .providers.factory import store_root_folder
    from .providers.google_drive import DRIVE_SCOPE, GoogleDriveProvider

    settings = _settings(args)
    init_db(settings)
    credentials_file = settings.drive_credentials_file
    if not credentials_file.is_file():
        raise LDHError(
            422,
            "drive_credentials_missing",
            f"OAuth client JSON not found at {credentials_file}. Create a Google Cloud OAuth 'Desktop app' client, "
            "download its JSON, and save it at that path with mode 0600.",
        )
    try:
        from google_auth_oauthlib.flow import InstalledAppFlow
    except ImportError as exc:  # pragma: no cover
        raise LDHError(500, "drive_library_missing", "Install Google Drive dependencies: pip install 'local-data-hub[drive]'") from exc
    flow = InstalledAppFlow.from_client_secrets_file(str(credentials_file), scopes=[DRIVE_SCOPE])
    credentials = flow.run_local_server(
        port=args.port or settings.drive_oauth_port,
        open_browser=not args.no_browser,
        access_type="offline",
        prompt="consent",
    )
    token_path = settings.drive_token_file
    token_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = token_path.with_name(f".{token_path.name}.tmp")
    tmp.write_text(credentials.to_json(), encoding="utf-8")
    os.chmod(tmp, 0o600)
    os.replace(tmp, token_path)

    provider = GoogleDriveProvider(settings, root_folder_id=args.root_folder_id or None)
    folder_id = provider.ensure_root()
    conn = connect(settings)
    try:
        with write_tx(conn):
            store_root_folder(conn, folder_id)
    finally:
        conn.close()
    _emit(
        {
            "status": "authorized",
            "token_path": str(token_path),
            "root_folder_id": folder_id,
            "scope": DRIVE_SCOPE,
            "next_steps": "Set LDH_DRIVE_ENABLED=true and restart the API and drive worker services. No public sharing is created.",
        }
    )
    return 0


def cmd_status(args: argparse.Namespace) -> int:
    settings = _settings(args)
    if not settings.db_path.is_file():
        raise LDHError(409, "not_initialized", "Hub database not found. Run 'ldh init' first.")
    conn = connect(settings)
    try:
        payload, http_status = status_service.readiness(conn, settings, ObjectStore(settings))
    finally:
        conn.close()
    _emit(payload)
    return 0 if http_status == 200 else 1


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------
def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--data-dir", default=None, help="Override LDH_DATA_DIR for this command.")

    parser = argparse.ArgumentParser(prog="ldh", description="Local Data Hub administration CLI")
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("init", parents=[common], help="Create data directories and apply database migrations.")

    p = sub.add_parser("create-owner", parents=[common], help="Create the local owner account (no default password).")
    p.add_argument("--username", required=True)
    p.add_argument("--password-stdin", action="store_true", help="Read the password from the first line of stdin.")

    p = sub.add_parser("set-password", parents=[common], help="Change the owner password and revoke active sessions.")
    p.add_argument("--username", required=True)
    p.add_argument("--password-stdin", action="store_true")

    p = sub.add_parser("create-source", parents=[common], help="Register a producer application.")
    p.add_argument("--slug", required=True)
    p.add_argument("--name", required=True)
    p.add_argument("--description", default="")

    p = sub.add_parser("create-key", parents=[common], help="Generate an ingestion API key for a source application.")
    p.add_argument("--source", required=True, help="Source slug or id")
    p.add_argument("--label", default="")

    p = sub.add_parser("list-sources", parents=[common], help="List source applications and API keys.")
    p.add_argument("--show-keys", action="store_true")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("revoke-key", parents=[common], help="Revoke an API key by id or prefix.")
    group = p.add_mutually_exclusive_group(required=True)
    group.add_argument("--id")
    group.add_argument("--prefix")

    p = sub.add_parser("enable-source", parents=[common], help="Enable ingestion for a source application.")
    p.add_argument("source")
    p = sub.add_parser("disable-source", parents=[common], help="Disable ingestion for a source application (assets are kept).")
    p.add_argument("source")

    sub.add_parser("verify-all", parents=[common], help="Verify SHA-256 of every local object against the catalogue.")
    sub.add_parser("verify-remote", parents=[common], help="Queue remote replica verification jobs.")
    sub.add_parser("expire-uploads", parents=[common], help="Reconcile stale uploads and expire abandoned ones.")

    p = sub.add_parser("backup", parents=[common], help="Create a consistent backup of the catalogue and objects.")
    p.add_argument("--dest", default=None, help="Backup destination directory (default: $LDH_DATA_DIR/backups).")
    p.add_argument("--keep", type=int, default=None, help="Keep only the newest N backups in the destination.")

    p = sub.add_parser("restore", parents=[common], help="Restore a backup into the configured (empty) data directory.")
    p.add_argument("--from", dest="source", required=True, help="Backup directory created by 'ldh backup'.")

    p = sub.add_parser("drive-auth", parents=[common], help="Authorize Google Drive (OAuth loopback flow) and ensure the private hub root folder.")
    p.add_argument("--root-folder-id", default=None, help="Use an existing Drive folder selected/owned by the authorizing account.")
    p.add_argument("--port", type=int, default=None)
    p.add_argument("--no-browser", action="store_true")

    p = sub.add_parser("status", parents=[common], help="Print readiness checks as JSON.")
    p.add_argument("--json", action="store_true", help="(output is always JSON)")
    return parser


def main(argv: list[str] | None = None) -> None:
    parser = build_parser()
    args = parser.parse_args(argv)
    handlers = {
        "init": cmd_init,
        "create-owner": cmd_create_owner,
        "set-password": cmd_set_password,
        "create-source": cmd_create_source,
        "create-key": cmd_create_key,
        "list-sources": cmd_list_sources,
        "revoke-key": cmd_revoke_key,
        "enable-source": lambda a: cmd_set_source_enabled(a, True),
        "disable-source": lambda a: cmd_set_source_enabled(a, False),
        "verify-all": cmd_verify_all,
        "verify-remote": cmd_verify_remote,
        "expire-uploads": cmd_expire_uploads,
        "backup": cmd_backup,
        "restore": cmd_restore,
        "drive-auth": cmd_drive_auth,
        "status": cmd_status,
    }
    try:
        code = handlers[args.command](args)
    except LDHError as exc:
        print(json.dumps({"error": {"code": exc.code, "message": exc.message}}, ensure_ascii=False), file=sys.stderr)
        raise SystemExit(1)
    raise SystemExit(code)


if __name__ == "__main__":  # pragma: no cover
    main()
