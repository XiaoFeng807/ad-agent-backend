"""Verify the independently pinned business file for a sealed SQLite deployment."""

from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3


ENV = "STOREPILOT_DB_IDENTITY_FILE"
BUSINESS = "business.sqlite3"
REQUIRED_COLUMNS = {
    "users": {"id"},
    "sessions": {"user_id", "token"},
    "ad_plans": {"id", "archived_at"},
    "plan_metric_bindings": {"plan_id", "source_id", "data_version"},
    "diagnosis_pause_receipts": {"action_id"},
    "chat_group_pause_receipts": {"action_id"},
    "chat_group_runs": {"run_id", "status"},
    "order_shop_access": {"source", "shop_id", "user_id"},
    "shop_orders": {"source", "shop_id", "order_id", "source_updated_at"},
    "shop_order_items": {"source", "shop_id", "order_id", "item_id"},
    "order_ingestion_runs": {"id", "source", "outcome"},
    "order_sales_coverage": {"source", "shop_id", "declaration"},
    "order_sales_mappings": {"source", "shop_id", "sku"},
    "order_sales_inputs": {"id", "source_updated_at", "outcome"},
    "order_sales_pending": {"source_revision", "batch_id"},
    "listing_order_sales_snapshots": {"snapshot_id", "version", "source_revision"},
    "order_sales_publications": {"sequence", "snapshot_id", "batch_id"},
    "order_sync_requests": {"request_id", "generation", "lease_until", "receipt"},
    "order_sync_attempts": {"request_id", "generation", "state"},
    "inspection_subscriptions": {"subscription_id", "order_after", "report_after"},
    "inspection_subscription_deliveries": {"subscription_id", "kind", "position"},
    "inspection_task_report_cursors": {"task_id"},
    "inspection_tasks": {"task_id", "current_run_id", "state"},
    "inspection_task_rounds": {"run_id", "task_id"},
    "search_term_report_imports": {"import_id", "version", "manifest"},
    "background_inspections": {"run_id", "generation", "executor_id", "finalized"},
    "background_inspection_checkpoints": {"run_id"},
    "listing_change_proposals": {"action_id", "snapshot"},
    "listing_change_receipts": {"action_id"},
}


def enabled():
    return ENV in os.environ


def _file_identity(path):
    info = path.stat()
    return [info.st_dev, info.st_ino]


def describe(path, state="active"):
    """Measure the verified mount before publishing its pin outside the data root."""
    path = Path(path).resolve(strict=True)
    if path.name != BUSINESS or not path.is_file() or state not in {"active", "staged"}:
        raise ValueError("invalid sealed database or activation state")
    return {"format": 1, "state": state, "database": str(path), "file": _file_identity(path),
            "directory": _file_identity(path.parent)}


def _check_physical(path, expected):
    if describe(path) != expected:
        raise ValueError("sealed database does not match the approved file and volume")
    legacy = path.parent / "ad_agent.db"
    if legacy.exists() or legacy.is_symlink():
        raise ValueError("competing legacy database in sealed data root")


def verify_open(conn, path, expected, *, schema=False):
    main = next((row[2] for row in conn.execute("PRAGMA database_list") if row[1] == "main"), "")
    if not main or Path(main).resolve() != path:
        raise ValueError("SQLite opened an unexpected main database")
    _check_physical(path, expected)
    if schema:
        for table, required in REQUIRED_COLUMNS.items():
            if not required <= {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}:
                raise ValueError("sealed database requires offline schema preparation")


def preflight(path, *, timeout=5.0):
    """Check the external pin and required schema without creating a file or a write connection."""
    if not enabled():
        return None
    if path is None or not Path(path).is_absolute():
        raise ValueError("sealed storage requires an explicit absolute business database")
    path = Path(path).resolve()
    raw = Path(os.environ[ENV])
    if not raw.is_absolute():
        raise ValueError("sealed database identity file must be absolute")
    pin = raw.resolve(strict=True)
    if pin.is_relative_to(path.parent):
        raise ValueError("sealed database identity pin must live outside the data root")
    expected = json.loads(pin.read_text(encoding="utf-8"))
    if (not isinstance(expected, dict) or expected.get("format") != 1 or expected.get("state") != "active"
            or expected.get("database") != str(path)):
        raise ValueError("sealed database has no matching active deployment pin")
    _check_physical(path, expected)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=timeout)) as probe:
        verify_open(probe, path, expected, schema=True)
    return expected
