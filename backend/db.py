"""
SQLite database layer for ArthaOps Financial Automation SaaS.

Key accounting & control invariants (per Build Plan v1.0 & GPT Comments):
1. Strict tenant isolation: every table carries tenant_id and queries filter by it.
2. Immutable General Ledger: posted vouchers and ledger_entries cannot be UPDATEd or DELETEd
   (enforced by SQLite triggers). Corrections must use offsetting Reversal Vouchers.
3. Balanced vouchers: SUM(debit) == SUM(credit) enforced inside a transaction before commit.
4. Non-disableable MCA Edit Log (Rule 3(1) audit trail): append-only audit_log table.
5. Idempotent posting: unique idempotency_key prevents duplicate voucher creation on retries.
"""

import json
import os
try:
    import pysqlite3.dbapi2 as sqlite3
except ImportError:
    import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
DB_PATH = Path(os.environ.get("ARTHAOPS_DB_PATH", str(DATA_DIR / "arthaops.db")))

RULE_VERSION = "IN-GST-TDS-2026.1"


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:10]}"


def get_connection() -> sqlite3.Connection:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH), timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute("PRAGMA journal_mode = WAL;")
    return conn


@contextmanager
def db_tx():
    conn = get_connection()
    before_changes = conn.total_changes
    try:
        yield conn
        conn.commit()
        if conn.total_changes > before_changes:
            from .firestore_sync import push_snapshot
            push_snapshot(conn)
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS tenants (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    gstin TEXT NOT NULL,
    pan TEXT NOT NULL,
    state_code TEXT NOT NULL,
    state_name TEXT NOT NULL,
    monthly_fee_inr REAL NOT NULL DEFAULT 4000,
    infra_cost_inr REAL NOT NULL DEFAULT 400,
    ocr_api_cost_inr REAL NOT NULL DEFAULT 300,
    support_cost_inr REAL NOT NULL DEFAULT 800,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS accounts (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    code TEXT NOT NULL,
    name TEXT NOT NULL,
    type TEXT NOT NULL CHECK (type IN ('Asset', 'Liability', 'Equity', 'Income', 'Expense')),
    is_system INTEGER NOT NULL DEFAULT 1,
    UNIQUE (tenant_id, code),
    FOREIGN KEY (tenant_id) REFERENCES tenants(id)
);

CREATE TABLE IF NOT EXISTS vendors (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    name TEXT NOT NULL,
    gstin TEXT NOT NULL,
    pan TEXT NOT NULL,
    state_code TEXT NOT NULL,
    default_tds_section TEXT,
    bank_account_masked TEXT NOT NULL,
    bank_ifsc TEXT NOT NULL,
    beneficiary_verified INTEGER NOT NULL DEFAULT 1,
    beneficiary_changed_at TEXT,
    fy_paid_cumulative REAL NOT NULL DEFAULT 0,
    msme_udyam_number TEXT,
    msme_category TEXT DEFAULT 'None',
    msme_activity TEXT,
    msme_credit_days INTEGER DEFAULT 15,
    pan_status TEXT DEFAULT 'valid',
    upi_vpa TEXT,
    vendor_email TEXT,
    vendor_phone TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (tenant_id, gstin),
    FOREIGN KEY (tenant_id) REFERENCES tenants(id)
);

CREATE TABLE IF NOT EXISTS customers (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    name TEXT NOT NULL,
    gstin TEXT NOT NULL,
    state_code TEXT NOT NULL,
    email TEXT,
    phone TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (tenant_id, gstin),
    FOREIGN KEY (tenant_id) REFERENCES tenants(id)
);

CREATE TABLE IF NOT EXISTS bills (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    vendor_id TEXT,
    vendor_name TEXT NOT NULL,
    vendor_gstin TEXT NOT NULL,
    vendor_state_code TEXT NOT NULL,
    invoice_number TEXT NOT NULL,
    invoice_date TEXT NOT NULL,
    due_date TEXT NOT NULL,
    hsn_sac TEXT NOT NULL,
    description TEXT NOT NULL,
    taxable_amount REAL NOT NULL,
    gst_rate REAL NOT NULL,
    cgst_amount REAL NOT NULL DEFAULT 0,
    sgst_amount REAL NOT NULL DEFAULT 0,
    igst_amount REAL NOT NULL DEFAULT 0,
    gross_amount REAL NOT NULL,
    tds_section TEXT,
    tds_rate REAL NOT NULL DEFAULT 0,
    tds_amount REAL NOT NULL DEFAULT 0,
    net_payable REAL NOT NULL,
    source_type TEXT NOT NULL DEFAULT 'upload',
    source_filename TEXT,
    ocr_confidence REAL NOT NULL DEFAULT 0.96,
    status TEXT NOT NULL CHECK (status IN ('draft', 'needs_review', 'approved', 'posted', 'rejected', 'paid')),
    exceptions_json TEXT NOT NULL DEFAULT '[]',
    rule_version TEXT NOT NULL,
    maker_id TEXT NOT NULL,
    checker_id TEXT,
    voucher_id TEXT,
    idempotency_key TEXT UNIQUE,
    beneficiary_reapproval_required INTEGER NOT NULL DEFAULT 0,
    amount_paid REAL NOT NULL DEFAULT 0,
    credit_note_adjusted REAL NOT NULL DEFAULT 0,
    advance_adjusted REAL NOT NULL DEFAULT 0,
    balance_due REAL NOT NULL DEFAULT 0,
    payment_status TEXT NOT NULL DEFAULT 'unpaid' CHECK (payment_status IN ('unpaid', 'partially_paid', 'paid')),
    acceptance_date TEXT,
    msme_due_date TEXT,
    expense_account_code TEXT DEFAULT '5010',
    expense_account_name TEXT DEFAULT 'Cloud & Software Expenses',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (tenant_id) REFERENCES tenants(id)
);

CREATE TABLE IF NOT EXISTS sales_invoices (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    customer_id TEXT,
    customer_name TEXT NOT NULL,
    customer_gstin TEXT NOT NULL,
    customer_state_code TEXT NOT NULL,
    invoice_number TEXT NOT NULL,
    invoice_date TEXT NOT NULL,
    due_date TEXT NOT NULL,
    hsn_sac TEXT NOT NULL,
    description TEXT NOT NULL,
    taxable_amount REAL NOT NULL,
    gst_rate REAL NOT NULL,
    cgst_amount REAL NOT NULL DEFAULT 0,
    sgst_amount REAL NOT NULL DEFAULT 0,
    igst_amount REAL NOT NULL DEFAULT 0,
    total_amount REAL NOT NULL,
    irn TEXT,
    status TEXT NOT NULL CHECK (status IN ('sent', 'overdue', 'partially_paid', 'paid')),
    amount_paid REAL NOT NULL DEFAULT 0,
    voucher_id TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (tenant_id, invoice_number),
    FOREIGN KEY (tenant_id) REFERENCES tenants(id)
);

CREATE TABLE IF NOT EXISTS vouchers (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    voucher_number TEXT NOT NULL,
    voucher_type TEXT NOT NULL CHECK (voucher_type IN ('PURCHASE', 'SALES', 'PAYMENT', 'RECEIPT', 'JOURNAL', 'REVERSAL')),
    posting_date TEXT NOT NULL,
    narration TEXT NOT NULL,
    source_doc_type TEXT,
    source_doc_id TEXT,
    idempotency_key TEXT UNIQUE,
    total_debit REAL NOT NULL,
    total_credit REAL NOT NULL,
    reversal_of_voucher_id TEXT,
    is_reversed INTEGER NOT NULL DEFAULT 0,
    created_by TEXT NOT NULL,
    rule_version TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE (tenant_id, voucher_number),
    FOREIGN KEY (tenant_id) REFERENCES tenants(id)
);

CREATE TABLE IF NOT EXISTS ledger_entries (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    voucher_id TEXT NOT NULL,
    account_code TEXT NOT NULL,
    account_name TEXT NOT NULL,
    debit REAL NOT NULL DEFAULT 0,
    credit REAL NOT NULL DEFAULT 0,
    party_name TEXT,
    posting_date TEXT NOT NULL,
    FOREIGN KEY (tenant_id) REFERENCES tenants(id),
    FOREIGN KEY (voucher_id) REFERENCES vouchers(id)
);

CREATE TABLE IF NOT EXISTS bank_transactions (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    txn_date TEXT NOT NULL,
    utr_ref TEXT NOT NULL,
    description TEXT NOT NULL,
    amount REAL NOT NULL,
    txn_type TEXT NOT NULL CHECK (txn_type IN ('DEBIT', 'CREDIT')),
    match_status TEXT NOT NULL CHECK (match_status IN ('unmatched', 'suggested', 'matched', 'ignored')),
    matched_doc_type TEXT,
    matched_doc_id TEXT,
    match_confidence REAL NOT NULL DEFAULT 0,
    match_reason TEXT,
    settlement_voucher_id TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (tenant_id, utr_ref, amount, txn_date),
    FOREIGN KEY (tenant_id) REFERENCES tenants(id)
);

CREATE TABLE IF NOT EXISTS ims_items (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    supplier_name TEXT NOT NULL,
    supplier_gstin TEXT NOT NULL,
    invoice_number TEXT NOT NULL,
    invoice_date TEXT NOT NULL,
    doc_type TEXT NOT NULL CHECK (doc_type IN ('INV', 'CN', 'DN')),
    taxable_amount REAL NOT NULL,
    gst_amount REAL NOT NULL,
    total_amount REAL NOT NULL,
    books_bill_id TEXT,
    books_match_status TEXT NOT NULL CHECK (books_match_status IN ('matched', 'amount_mismatch', 'missing_in_books', 'missing_in_ims')),
    ims_action TEXT NOT NULL CHECK (ims_action IN ('pending', 'accepted', 'rejected')),
    tax_period TEXT NOT NULL,
    pending_periods_held INTEGER NOT NULL DEFAULT 0,
    gstr3b_filed INTEGER NOT NULL DEFAULT 0,
    itc_eligible INTEGER NOT NULL DEFAULT 1,
    notes TEXT,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (tenant_id) REFERENCES tenants(id)
);

CREATE TABLE IF NOT EXISTS compliance_tasks (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    title TEXT NOT NULL,
    category TEXT NOT NULL CHECK (category IN ('GST', 'TDS', 'PF/ESI', 'PT', 'MCA')),
    tax_period TEXT NOT NULL,
    due_date TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('filed', 'ready', 'in_progress', 'attention')),
    estimated_liability REAL NOT NULL DEFAULT 0,
    owner_role TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY (tenant_id) REFERENCES tenants(id)
);

-- Non-disableable MCA Edit Log (Rule 3(1) Companies (Accounts) Rules)
CREATE TABLE IF NOT EXISTS audit_log (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    action TEXT NOT NULL,
    actor TEXT NOT NULL,
    actor_role TEXT NOT NULL,
    rule_version TEXT NOT NULL,
    diff_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS integrations (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    provider_key TEXT NOT NULL CHECK (provider_key IN ('tallyprime', 'gstn_gsp', 'razorpayx', 'whatsapp_business', 'ocr_engine')),
    display_name TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN ('disconnected', 'configured', 'connected', 'error')) DEFAULT 'disconnected',
    environment TEXT NOT NULL CHECK (environment IN ('sandbox', 'production')) DEFAULT 'sandbox',
    endpoint_url TEXT,
    account_identifier TEXT,
    secret_hint TEXT,
    secret_sha256 TEXT,
    config_json TEXT NOT NULL DEFAULT '{}',
    last_tested_at TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE (tenant_id, provider_key),
    FOREIGN KEY (tenant_id) REFERENCES tenants(id)
);

CREATE TABLE IF NOT EXISTS webhook_events (
    id TEXT PRIMARY KEY,
    provider_key TEXT NOT NULL,
    event_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    tenant_id TEXT,
    signature_verified INTEGER NOT NULL DEFAULT 0,
    payload_sha256 TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'processed',
    received_at TEXT NOT NULL,
    UNIQUE (provider_key, event_id)
);

CREATE TABLE IF NOT EXISTS payment_batches (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    batch_number TEXT NOT NULL,
    scheduled_date TEXT NOT NULL,
    payment_mode TEXT NOT NULL CHECK (payment_mode IN ('NEFT', 'RTGS', 'IMPS', 'UPI')),
    bank_account_code TEXT NOT NULL DEFAULT '1010',
    status TEXT NOT NULL DEFAULT 'DRAFT' CHECK (status IN ('DRAFT', 'SCHEDULED', 'APPROVED', 'PROCESSING', 'PAID', 'FAILED', 'REVERSED')),
    total_amount REAL NOT NULL DEFAULT 0,
    item_count INTEGER NOT NULL DEFAULT 0,
    creator_id TEXT NOT NULL,
    approver_id TEXT,
    approved_at TEXT,
    executed_at TEXT,
    notes TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (tenant_id, batch_number),
    FOREIGN KEY (tenant_id) REFERENCES tenants(id)
);

CREATE TABLE IF NOT EXISTS payment_batch_items (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    batch_id TEXT NOT NULL,
    vendor_id TEXT NOT NULL,
    bill_id TEXT NOT NULL,
    amount REAL NOT NULL CHECK (amount > 0),
    payment_mode TEXT NOT NULL CHECK (payment_mode IN ('NEFT', 'RTGS', 'IMPS', 'UPI')),
    status TEXT NOT NULL DEFAULT 'PENDING' CHECK (status IN ('PENDING', 'PAID', 'FAILED', 'REVERSED')),
    utr_ref TEXT,
    voucher_id TEXT,
    error_reason TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY (tenant_id) REFERENCES tenants(id),
    FOREIGN KEY (batch_id) REFERENCES payment_batches(id),
    FOREIGN KEY (vendor_id) REFERENCES vendors(id),
    FOREIGN KEY (bill_id) REFERENCES bills(id),
    FOREIGN KEY (voucher_id) REFERENCES vouchers(id)
);

CREATE TABLE IF NOT EXISTS vendor_payments (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    vendor_id TEXT NOT NULL,
    payment_date TEXT NOT NULL,
    payment_mode TEXT NOT NULL CHECK (payment_mode IN ('NEFT', 'RTGS', 'IMPS', 'UPI')),
    total_amount REAL NOT NULL CHECK (total_amount > 0),
    utr_ref TEXT,
    batch_id TEXT,
    voucher_id TEXT,
    status TEXT NOT NULL DEFAULT 'settled' CHECK (status IN ('settled', 'failed', 'reversed')),
    idempotency_key TEXT UNIQUE,
    notes TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY (tenant_id) REFERENCES tenants(id),
    FOREIGN KEY (vendor_id) REFERENCES vendors(id),
    FOREIGN KEY (batch_id) REFERENCES payment_batches(id),
    FOREIGN KEY (voucher_id) REFERENCES vouchers(id)
);

CREATE TABLE IF NOT EXISTS payment_allocations (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    payment_id TEXT NOT NULL,
    bill_id TEXT NOT NULL,
    amount_allocated REAL NOT NULL CHECK (amount_allocated > 0),
    created_at TEXT NOT NULL,
    FOREIGN KEY (tenant_id) REFERENCES tenants(id),
    FOREIGN KEY (payment_id) REFERENCES vendor_payments(id),
    FOREIGN KEY (bill_id) REFERENCES bills(id)
);

CREATE TABLE IF NOT EXISTS vendor_credits (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    vendor_id TEXT NOT NULL,
    credit_type TEXT NOT NULL CHECK (credit_type IN ('ADVANCE', 'CREDIT_NOTE')),
    reference_number TEXT NOT NULL,
    credit_date TEXT NOT NULL,
    total_amount REAL NOT NULL CHECK (total_amount > 0),
    amount_applied REAL NOT NULL DEFAULT 0 CHECK (amount_applied >= 0),
    status TEXT NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'partially_applied', 'applied')),
    voucher_id TEXT,
    notes TEXT,
    created_at TEXT NOT NULL,
    UNIQUE (tenant_id, vendor_id, reference_number),
    FOREIGN KEY (tenant_id) REFERENCES tenants(id),
    FOREIGN KEY (vendor_id) REFERENCES vendors(id),
    FOREIGN KEY (voucher_id) REFERENCES vouchers(id)
);

CREATE TABLE IF NOT EXISTS tds_challans (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    tax_period TEXT NOT NULL,
    fy TEXT NOT NULL,
    quarter TEXT NOT NULL CHECK (quarter IN ('Q1', 'Q2', 'Q3', 'Q4')),
    tds_section TEXT NOT NULL,
    bsr_code TEXT NOT NULL,
    challan_serial_no TEXT NOT NULL,
    deposit_date TEXT NOT NULL,
    tds_amount REAL NOT NULL CHECK (tds_amount >= 0),
    interest_amount REAL NOT NULL DEFAULT 0 CHECK (interest_amount >= 0),
    late_fee_amount REAL NOT NULL DEFAULT 0 CHECK (late_fee_amount >= 0),
    total_amount REAL NOT NULL CHECK (total_amount > 0),
    utr_ref TEXT,
    voucher_id TEXT,
    idempotency_key TEXT UNIQUE,
    created_at TEXT NOT NULL,
    UNIQUE (tenant_id, bsr_code, challan_serial_no, deposit_date),
    FOREIGN KEY (tenant_id) REFERENCES tenants(id),
    FOREIGN KEY (voucher_id) REFERENCES vouchers(id)
);

CREATE INDEX IF NOT EXISTS idx_payment_batches_tenant_status ON payment_batches(tenant_id, status);
CREATE INDEX IF NOT EXISTS idx_payment_batch_items_batch ON payment_batch_items(batch_id);
CREATE INDEX IF NOT EXISTS idx_payment_batch_items_bill_status ON payment_batch_items(bill_id, status);
CREATE INDEX IF NOT EXISTS idx_vendor_payments_tenant_vendor ON vendor_payments(tenant_id, vendor_id);
CREATE INDEX IF NOT EXISTS idx_payment_allocations_payment ON payment_allocations(payment_id);
CREATE INDEX IF NOT EXISTS idx_payment_allocations_bill ON payment_allocations(bill_id);
CREATE INDEX IF NOT EXISTS idx_vendor_credits_tenant_vendor ON vendor_credits(tenant_id, vendor_id, status);
CREATE INDEX IF NOT EXISTS idx_tds_challans_tenant_fy_q ON tds_challans(tenant_id, fy, quarter, tds_section);

-- Triggers to enforce immutability of posted vouchers, ledger entries & MCA Edit Log
CREATE TRIGGER IF NOT EXISTS prevent_voucher_delete
BEFORE DELETE ON vouchers
BEGIN
    SELECT RAISE(ABORT, 'Immutable ledger: posted vouchers cannot be deleted. Create a reversal voucher instead.');
END;

CREATE TRIGGER IF NOT EXISTS prevent_voucher_financial_update
BEFORE UPDATE OF voucher_number, voucher_type, posting_date, narration, total_debit, total_credit, tenant_id ON vouchers
BEGIN
    SELECT RAISE(ABORT, 'Immutable ledger: voucher financial fields cannot be modified. Create a reversal voucher instead.');
END;

CREATE TRIGGER IF NOT EXISTS prevent_ledger_update
BEFORE UPDATE ON ledger_entries
BEGIN
    SELECT RAISE(ABORT, 'Immutable ledger: posted ledger_entries cannot be modified. Create a reversal voucher instead.');
END;

CREATE TRIGGER IF NOT EXISTS prevent_ledger_delete
BEFORE DELETE ON ledger_entries
BEGIN
    SELECT RAISE(ABORT, 'Immutable ledger: posted ledger_entries cannot be deleted. Create a reversal voucher instead.');
END;

CREATE TRIGGER IF NOT EXISTS prevent_audit_update
BEFORE UPDATE ON audit_log
BEGIN
    SELECT RAISE(ABORT, 'MCA Edit Log (Rule 3(1)): audit_log entries cannot be modified.');
END;

CREATE TRIGGER IF NOT EXISTS prevent_audit_delete
BEFORE DELETE ON audit_log
BEGIN
    SELECT RAISE(ABORT, 'MCA Edit Log (Rule 3(1)): audit_log entries cannot be deleted.');
END;
"""

INTEGRATION_CATALOG: List[Dict[str, Any]] = [
    {
        "provider_key": "tallyprime",
        "display_name": "TallyPrime Connector",
        "category": "Accounting Sync",
        "description": "Push balanced XML vouchers with deterministic GUIDs into TallyPrime (HTTP/ODBC bridge).",
        "default_endpoint": "http://localhost:9000",
        "required_fields": ["endpoint_url", "account_identifier"],
        "account_label": "Tally Company Name",
        "secret_label": "Connector Token (optional)",
    },
    {
        "provider_key": "gstn_gsp",
        "display_name": "GSP / GSTN IMS & GSTR-2B",
        "category": "GST Compliance",
        "description": "Sync GSTR-2B, IMS Accept/Reject/Pending actions, and recomputation status via an authorized GSP.",
        "default_endpoint": "https://api.gsp-sandbox.example.in/v1/ims",
        "required_fields": ["account_identifier", "secret"],
        "account_label": "GSTN Username / Client ID",
        "secret_label": "GSP API Secret",
    },
    {
        "provider_key": "razorpayx",
        "display_name": "RazorpayX Payouts & Webhooks",
        "category": "Connected Banking",
        "description": "Automated vendor payouts with maker-checker holds and HMAC-SHA256 webhook settlement reconciliation.",
        "default_endpoint": "https://api.razorpay.com/v1/payouts",
        "required_fields": ["account_identifier", "secret"],
        "account_label": "RazorpayX Key ID / Account No.",
        "secret_label": "API / Webhook Secret",
    },
    {
        "provider_key": "whatsapp_business",
        "display_name": "WhatsApp Business API",
        "category": "AR Collections",
        "description": "Send approved payment reminders and invoice links to customers via Meta Cloud API / Gupshup.",
        "default_endpoint": "https://graph.facebook.com/v20.0",
        "required_fields": ["account_identifier", "secret"],
        "account_label": "Phone Number ID",
        "secret_label": "Permanent Access Token",
    },
    {
        "provider_key": "ocr_engine",
        "display_name": "OCR & Email Intake Engine",
        "category": "Bill Capture",
        "description": "Parse PDF invoices and forwarded vendor emails using AWS Textract, Google Document AI, or local parser.",
        "default_endpoint": "internal://deterministic-ocr",
        "required_fields": ["endpoint_url"],
        "account_label": "Forwarding Inbox / Project ID",
        "secret_label": "Provider API Key",
    },
]


def mask_secret(raw: Optional[str]) -> Optional[str]:
    val = (raw or "").strip()
    if not val:
        return None
    if len(val) <= 4:
        return "••••"
    return f"••••{val[-4:]}"


def hash_secret(raw: Optional[str]) -> Optional[str]:
    import hashlib
    val = (raw or "").strip()
    if not val:
        return None
    return hashlib.sha256(val.encode("utf-8")).hexdigest()


def mask_bank_account(account_no: str) -> str:
    cleaned = "".join(ch for ch in (account_no or "") if ch.isalnum())
    if not cleaned:
        return "XXXX-XXXX-0000"
    last4 = cleaned[-4:]
    return f"XXXX-XXXX-{last4}"


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r["name"] for r in conn.execute(f'PRAGMA table_info("{table}")').fetchall()}


def backfill_bill_balances(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        UPDATE bills
        SET amount_paid = CASE WHEN amount_paid = 0 THEN net_payable ELSE amount_paid END,
            balance_due = 0,
            payment_status = 'paid'
        WHERE status = 'paid' AND (payment_status != 'paid' OR balance_due != 0)
        """
    )
    conn.execute(
        """
        UPDATE bills
        SET balance_due = MAX(0, ROUND(net_payable - amount_paid - credit_note_adjusted - advance_adjusted, 2)),
            payment_status = CASE
                WHEN MAX(0, ROUND(net_payable - amount_paid - credit_note_adjusted - advance_adjusted, 2)) <= 0.01
                     AND (amount_paid > 0 OR credit_note_adjusted > 0 OR advance_adjusted > 0) THEN 'paid'
                WHEN (amount_paid > 0 OR credit_note_adjusted > 0 OR advance_adjusted > 0) THEN 'partially_paid'
                ELSE 'unpaid'
            END
        WHERE status != 'paid'
          AND payment_status = 'unpaid'
          AND balance_due = 0
          AND net_payable > 0
          AND amount_paid = 0
          AND credit_note_adjusted = 0
          AND advance_adjusted = 0
        """
    )


def init_db() -> None:
    with db_tx() as conn:
        conn.executescript(SCHEMA_SQL)

        vendor_cols = _table_columns(conn, "vendors")
        vendor_migrations = [
            ("msme_udyam_number", "TEXT"),
            ("msme_category", "TEXT DEFAULT 'None'"),
            ("msme_activity", "TEXT"),
            ("msme_credit_days", "INTEGER DEFAULT 15"),
            ("pan_status", "TEXT DEFAULT 'valid'"),
            ("upi_vpa", "TEXT"),
            ("vendor_email", "TEXT"),
            ("vendor_phone", "TEXT"),
        ]
        for col_name, col_def in vendor_migrations:
            if col_name not in vendor_cols:
                conn.execute(f'ALTER TABLE vendors ADD COLUMN {col_name} {col_def}')

        bill_cols = _table_columns(conn, "bills")
        bill_migrations = [
            ("amount_paid", "REAL NOT NULL DEFAULT 0"),
            ("credit_note_adjusted", "REAL NOT NULL DEFAULT 0"),
            ("advance_adjusted", "REAL NOT NULL DEFAULT 0"),
            ("balance_due", "REAL NOT NULL DEFAULT 0"),
            ("payment_status", "TEXT NOT NULL DEFAULT 'unpaid' CHECK (payment_status IN ('unpaid', 'partially_paid', 'paid'))"),
            ("acceptance_date", "TEXT"),
            ("msme_due_date", "TEXT"),
            ("expense_account_code", "TEXT DEFAULT '5010'"),
            ("expense_account_name", "TEXT DEFAULT 'Cloud & Software Expenses'"),
        ]
        for col_name, col_def in bill_migrations:
            if col_name not in bill_cols:
                conn.execute(f'ALTER TABLE bills ADD COLUMN {col_name} {col_def}')

        conn.execute("CREATE INDEX IF NOT EXISTS idx_bills_tenant_payment_status ON bills(tenant_id, payment_status)")
        backfill_bill_balances(conn)


def write_audit(
    conn: sqlite3.Connection,
    tenant_id: str,
    entity_type: str,
    entity_id: str,
    action: str,
    actor: str = "System",
    actor_role: str = "Automation",
    diff: Optional[Dict[str, Any]] = None,
) -> None:
    conn.execute(
        """
        INSERT INTO audit_log (id, tenant_id, entity_type, entity_id, action, actor, actor_role, rule_version, diff_json, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            new_id("aud"),
            tenant_id,
            entity_type,
            entity_id,
            action,
            actor,
            actor_role,
            RULE_VERSION,
            json.dumps(diff or {}),
            utc_now(),
        ),
    )


def post_balanced_voucher(
    conn: sqlite3.Connection,
    *,
    tenant_id: str,
    voucher_type: str,
    posting_date: str,
    narration: str,
    entries: List[Dict[str, Any]],
    source_doc_type: Optional[str] = None,
    source_doc_id: Optional[str] = None,
    idempotency_key: Optional[str] = None,
    reversal_of_voucher_id: Optional[str] = None,
    created_by: str = "Controller",
    actor_role: str = "Accountant",
) -> Dict[str, Any]:
    """
    Posts a strictly balanced double-entry voucher.
    Returns existing voucher if idempotency_key was already processed.
    """
    if idempotency_key:
        existing = conn.execute(
            "SELECT * FROM vouchers WHERE idempotency_key = ? AND tenant_id = ?",
            (idempotency_key, tenant_id),
        ).fetchone()
        if existing:
            return dict(existing)

    total_debit = round(sum(float(e.get("debit", 0)) for e in entries), 2)
    total_credit = round(sum(float(e.get("credit", 0)) for e in entries), 2)

    if total_debit <= 0 or total_credit <= 0:
        raise ValueError("Voucher must contain positive debit and credit amounts.")
    if abs(total_debit - total_credit) > 0.01:
        raise ValueError(
            f"Unbalanced voucher blocked: Debit ({total_debit:.2f}) != Credit ({total_credit:.2f})"
        )

    count_row = conn.execute(
        "SELECT COUNT(*) AS c FROM vouchers WHERE tenant_id = ? AND voucher_type = ?",
        (tenant_id, voucher_type),
    ).fetchone()
    seq = (count_row["c"] if count_row else 0) + 1
    prefix_map = {
        "PURCHASE": "PB",
        "SALES": "SI",
        "PAYMENT": "PV",
        "RECEIPT": "RV",
        "JOURNAL": "JV",
        "REVERSAL": "REV",
    }
    voucher_number = f"{prefix_map.get(voucher_type, 'VCH')}-2627-{seq:04d}"
    voucher_id = new_id("vch")

    conn.execute(
        """
        INSERT INTO vouchers (
            id, tenant_id, voucher_number, voucher_type, posting_date, narration,
            source_doc_type, source_doc_id, idempotency_key, total_debit, total_credit,
            reversal_of_voucher_id, is_reversed, created_by, rule_version, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
        """,
        (
            voucher_id,
            tenant_id,
            voucher_number,
            voucher_type,
            posting_date,
            narration,
            source_doc_type,
            source_doc_id,
            idempotency_key,
            total_debit,
            total_credit,
            reversal_of_voucher_id,
            created_by,
            RULE_VERSION,
            utc_now(),
        ),
    )

    for entry in entries:
        debit = round(float(entry.get("debit", 0)), 2)
        credit = round(float(entry.get("credit", 0)), 2)
        if debit == 0 and credit == 0:
            continue
        conn.execute(
            """
            INSERT INTO ledger_entries (
                id, tenant_id, voucher_id, account_code, account_name, debit, credit, party_name, posting_date
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                new_id("le"),
                tenant_id,
                voucher_id,
                entry["account_code"],
                entry["account_name"],
                debit,
                credit,
                entry.get("party_name"),
                posting_date,
            ),
        )

    write_audit(
        conn,
        tenant_id=tenant_id,
        entity_type="voucher",
        entity_id=voucher_id,
        action="VOUCHER_POSTED" if voucher_type != "REVERSAL" else "VOUCHER_REVERSED",
        actor=created_by,
        actor_role=actor_role,
        diff={
            "voucher_number": voucher_number,
            "voucher_type": voucher_type,
            "total_debit": total_debit,
            "total_credit": total_credit,
            "source_doc_id": source_doc_id,
        },
    )

    return dict(conn.execute("SELECT * FROM vouchers WHERE id = ?", (voucher_id,)).fetchone())
