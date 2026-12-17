#!/usr/bin/env python3
"""Reference producer demonstrating the Local Data Hub SDK and durable outbox.

Workflow:
  1. ``enqueue`` — write a small evidence file and queue it in a local SQLite outbox.
     This never touches the network, so it works while the hub is offline.
  2. ``drain`` — deliver queued items to the hub with the stdlib-only SDK. Re-running
     drain is safe: delivered items are never resent and the hub is idempotent.

Examples
--------
Queue an item against an already-running hub (or offline)::

    python examples/producer_demo.py enqueue --state-dir /tmp/ldh-demo

Deliver the backlog (repeat after starting the hub)::

    python examples/producer_demo.py drain --state-dir /tmp/ldh-demo \\
        --base-url http://127.0.0.1:8787 --api-key "$LDH_API_KEY"

Show outbox contents::

    python examples/producer_demo.py status --state-dir /tmp/ldh-demo
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SDK_DIR = REPO_ROOT / "sdk"
if str(SDK_DIR) not in sys.path:
    sys.path.insert(0, str(SDK_DIR))

from ldh_client import LDHClient, Outbox, build_manifest  # noqa: E402


def _paths(state_dir: Path) -> tuple[Path, Path]:
    state_dir.mkdir(parents=True, exist_ok=True)
    return state_dir / "outbox.sqlite3", state_dir / "blobs"


def _write_demo_evidence(blobs_dir: Path, source_asset_id: str) -> Path:
    blobs_dir.mkdir(parents=True, exist_ok=True)
    path = blobs_dir / f"{source_asset_id}.txt"
    body = (
        "Reference producer evidence for Local Data Hub.\n"
        f"source_asset_id={source_asset_id}\n"
        "This file is intentionally small and deterministic.\n"
    )
    path.write_text(body, encoding="utf-8")
    return path


def cmd_enqueue(args: argparse.Namespace) -> int:
    outbox_path, blobs_dir = _paths(Path(args.state_dir))
    source_asset_id = args.source_asset_id or f"demo-{args.sequence}"
    blob = _write_demo_evidence(blobs_dir, source_asset_id)
    manifest = build_manifest(
        blob,
        source_asset_id=source_asset_id,
        asset_type="producer_demo_note",
        filename=f"{source_asset_id}.txt",
        mime_type="text/plain",
        tags=["demo", "producer"],
        metadata={"producer": "examples/producer_demo.py", "sequence": args.sequence},
    )
    with Outbox(outbox_path) as outbox:
        row_id = outbox.enqueue(source_asset_id, manifest, blob)
        stats = outbox.stats()
    print(json.dumps({"enqueued": row_id, "source_asset_id": source_asset_id, "outbox": stats}, indent=2))
    return 0


def cmd_drain(args: argparse.Namespace) -> int:
    outbox_path, _blobs_dir = _paths(Path(args.state_dir))
    with Outbox(outbox_path) as outbox:
        if args.force_failed:
            reset = outbox.retry_failed()
        else:
            reset = 0
        client = LDHClient(
            args.base_url,
            args.api_key,
            max_retries=args.max_retries,
            backoff_base=args.backoff_base,
        )
        summary = outbox.drain(
            client,
            limit=args.limit,
            backoff_base=args.backoff_base,
            backoff_max=args.backoff_max,
            max_attempts=args.max_attempts,
        )
        stats = outbox.stats()
        pending = [
            {"id": row.id, "dedupe_key": row.dedupe_key, "attempts": row.attempts, "next_attempt_at": row.next_attempt_at, "last_error": row.last_error}
            for row in outbox.rows(state="PENDING")
        ]
    print(json.dumps({"reset_failed": reset, "drain": summary, "outbox": stats, "pending": pending}, indent=2))
    return 0 if summary["failed"] == 0 else 2


def cmd_status(args: argparse.Namespace) -> int:
    outbox_path, _blobs_dir = _paths(Path(args.state_dir))
    with Outbox(outbox_path) as outbox:
        rows = [
            {
                "id": row.id,
                "dedupe_key": row.dedupe_key,
                "state": row.state,
                "attempts": row.attempts,
                "next_attempt_at": row.next_attempt_at,
                "upload_id": row.upload_id,
                "last_error": row.last_error,
                "sent_at": row.sent_at,
            }
            for row in outbox.rows()
        ]
        stats = outbox.stats()
    print(json.dumps({"outbox": stats, "rows": rows}, indent=2))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Local Data Hub reference producer (SDK + outbox demo)")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("enqueue", help="Write a demo evidence file and queue it locally (no network).")
    p.add_argument("--state-dir", default="./ldh-producer-demo-state", help="Directory for the demo outbox and blobs.")
    p.add_argument("--sequence", type=int, default=1)
    p.add_argument("--source-asset-id", default=None)
    p.set_defaults(func=cmd_enqueue)

    p = sub.add_parser("drain", help="Deliver queued items to the hub.")
    p.add_argument("--state-dir", default="./ldh-producer-demo-state")
    p.add_argument("--base-url", default="http://127.0.0.1:8787")
    p.add_argument("--api-key", required=True, help="Producer API key (ldh_...). Prefer passing via env/shell history-safe means.")
    p.add_argument("--limit", type=int, default=50)
    p.add_argument("--max-retries", type=int, default=1, help="Transport retries per HTTP request inside the SDK.")
    p.add_argument("--backoff-base", type=float, default=1.0)
    p.add_argument("--backoff-max", type=float, default=300.0)
    p.add_argument("--max-attempts", type=int, default=8)
    p.add_argument("--force-failed", action="store_true", help="Reset FAILED rows to PENDING before draining.")
    p.set_defaults(func=cmd_drain)

    p = sub.add_parser("status", help="Show outbox rows and counts.")
    p.add_argument("--state-dir", default="./ldh-producer-demo-state")
    p.set_defaults(func=cmd_status)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    raise SystemExit(main())
