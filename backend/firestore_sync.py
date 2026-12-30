"""
Firestore Enterprise persistence layer for ArthaOps (`arthaops-db`).
Hydrates local SQLite from Firestore on container cold-start and incrementally
syncs committed rows back to Firestore so all data persists across Cloud Run
restarts and scaling events.
"""

import hashlib
import json
import os
try:
    import pysqlite3.dbapi2 as sqlite3
except ImportError:
    import sqlite3
from pathlib import Path
from typing import Any, Dict, List, Optional

BASE_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = BASE_DIR / "firebase-applet-config.json"

SYNC_TABLES: List[str] = [
    "tenants",
    "accounts",
    "vendors",
    "customers",
    "bills",
    "sales_invoices",
    "vouchers",
    "ledger_entries",
    "bank_transactions",
    "ims_items",
    "compliance_tasks",
    "integrations",
    "webhook_events",
    "audit_log",
    "payment_batches",
    "payment_batch_items",
    "vendor_payments",
    "payment_allocations",
    "vendor_credits",
    "tds_challans",
]

_fs_client = None
_fs_init_attempted = False
_row_hashes: Dict[str, str] = {}


def is_firestore_enabled() -> bool:
    if os.environ.get("ARTHAOPS_DISABLE_FIRESTORE") == "1":
        return False
    # In automated unit tests using temporary DB paths, keep tests local & fast
    custom_db = os.environ.get("ARTHAOPS_DB_PATH", "")
    if custom_db and "/tmp" in custom_db and os.environ.get("ARTHAOPS_ENABLE_FIRESTORE") != "1":
        return False
    return bool(os.environ.get("K_SERVICE") or os.environ.get("ARTHAOPS_ENABLE_FIRESTORE") == "1")


def _get_client():
    global _fs_client, _fs_init_attempted
    if not is_firestore_enabled():
        return None
    if _fs_init_attempted:
        return _fs_client
    _fs_init_attempted = True
    try:
        import firebase_admin
        from firebase_admin import firestore

        project_id = None
        database_id = "arthaops-db"
        if CONFIG_PATH.exists():
            cfg = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            project_id = cfg.get("projectId")
            database_id = cfg.get("firestoreDatabaseId") or database_id

        if not firebase_admin._apps:
            opts = {"projectId": project_id} if project_id else {}
            firebase_admin.initialize_app(options=opts)

        _fs_client = firestore.client(database_id=database_id)
    except Exception:
        _fs_client = None
    return _fs_client


def _row_doc_id(table: str, row: Dict[str, Any]) -> str:
    if "id" in row and row["id"]:
        return str(row["id"]).replace("/", "_")
    raw = json.dumps(row, sort_keys=True, default=str)
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:20]


def hydrate_from_firestore(conn: sqlite3.Connection) -> bool:
    client = _get_client()
    if client is None:
        return False
    try:
        tenants_ref = client.collection("arthaops_tables").document("tenants").collection("rows")
        if not list(tenants_ref.limit(1).stream()):
            return False

        conn.execute("PRAGMA foreign_keys = OFF;")
        for table in SYNC_TABLES:
            rows_ref = client.collection("arthaops_tables").document(table).collection("rows")
            docs = list(rows_ref.stream())
            if not docs:
                continue
            for doc in docs:
                data = doc.to_dict() or {}
                if not data:
                    continue
                cols = list(data.keys())
                placeholders = ", ".join("?" for _ in cols)
                col_sql = ", ".join(f'"{c}"' for c in cols)
                vals = [data[c] for c in cols]
                # Use INSERT OR IGNORE so immutable triggers on ledger_entries/audit_log/vouchers never fire
                conn.execute(
                    f'INSERT OR IGNORE INTO "{table}" ({col_sql}) VALUES ({placeholders})',
                    vals,
                )
                cache_key = f"{table}:{doc.id}"
                _row_hashes[cache_key] = hashlib.sha1(
                    json.dumps(data, sort_keys=True, default=str).encode("utf-8")
                ).hexdigest()
        conn.execute("PRAGMA foreign_keys = ON;")
        return True
    except Exception:
        try:
            conn.execute("PRAGMA foreign_keys = ON;")
        except Exception:
            pass
        return False


def push_snapshot(conn: sqlite3.Connection) -> None:
    client = _get_client()
    if client is None:
        return
    try:
        batch = client.batch()
        ops = 0
        for table in SYNC_TABLES:
            rows = conn.execute(f'SELECT * FROM "{table}"').fetchall()
            col_ref = client.collection("arthaops_tables").document(table).collection("rows")
            for r in rows:
                data = dict(r)
                doc_id = _row_doc_id(table, data)
                digest = hashlib.sha1(
                    json.dumps(data, sort_keys=True, default=str).encode("utf-8")
                ).hexdigest()
                cache_key = f"{table}:{doc_id}"
                if _row_hashes.get(cache_key) == digest:
                    continue
                batch.set(col_ref.document(doc_id), data)
                _row_hashes[cache_key] = digest
                ops += 1
                if ops >= 400:
                    batch.commit()
                    batch = client.batch()
                    ops = 0
        if ops > 0:
            batch.commit()
    except Exception:
        # Never break an already-committed SQLite transaction on transient Firestore hiccup
        pass
