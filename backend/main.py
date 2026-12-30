"""
FastAPI backend for ArthaOps — Indian Financial Automation SaaS MVP.
Implements the exception-driven workflow and accounting controls from the Build Plan + GPT Comments.
"""

import csv
import hashlib
import hmac
import io
import json
import os
import urllib.parse
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, File, Form, HTTPException, Query, Request, Response, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .db import (
    INTEGRATION_CATALOG,
    RULE_VERSION,
    db_tx,
    hash_secret,
    mask_bank_account,
    mask_secret,
    new_id,
    post_balanced_voucher,
    utc_now,
    write_audit,
)
from .exports import (
    generate_audit_log_csv,
    generate_purchase_register_csv,
    generate_tally_xml,
    generate_tds_csv,
)
from .rules import (
    STATE_CODES,
    TDS_RULES,
    check_bill_exceptions,
    compute_gst_split,
    compute_tds,
    extract_text_from_upload,
    match_bank_transaction,
    parse_bill_text_ocr,
    validate_gstin,
)
from .seed import ensure_seeded, initialize_tenant_defaults

FRONTEND_DIR = Path(__file__).resolve().parent.parent / "frontend"
MAX_UPLOAD_BYTES = 5 * 1024 * 1024  # 5 MB safety limit
APP_VERSION = "1.1.0"
VALID_PROVIDER_KEYS = {p["provider_key"] for p in INTEGRATION_CATALOG}

app = FastAPI(title="ArthaOps API", version=APP_VERSION)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def add_security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Referrer-Policy"] = "strict-origin-when-cross-origin"
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    return response


@app.on_event("startup")
def startup() -> None:
    ensure_seeded()


# --- Pydantic Models ---

class TenantCreateRequest(BaseModel):
    name: str = Field(..., min_length=2, max_length=120)
    gstin: str
    pan: Optional[str] = None
    state_code: Optional[str] = None
    state_name: Optional[str] = None
    monthly_fee_inr: float = Field(default=4000.0, ge=0)
    opening_bank_balance: float = Field(default=0.0, ge=0)


class VendorCreateRequest(BaseModel):
    tenant_id: str
    name: str = Field(..., min_length=2, max_length=140)
    gstin: str
    pan: Optional[str] = None
    default_tds_section: str = "NONE"
    bank_account_number: Optional[str] = None
    bank_account_masked: Optional[str] = None
    bank_ifsc: str = "HDFC0000001"
    actor: str = "Rohan Mehta (Maker)"


class VendorBankUpdateRequest(BaseModel):
    bank_account_number: Optional[str] = None
    bank_account_masked: Optional[str] = None
    bank_ifsc: str = Field(..., min_length=4, max_length=20)
    actor: str = "Rohan Mehta (Maker)"
    actor_role: str = "Maker"
    reason: str = "Vendor bank details updated"


class VendorVerifyRequest(BaseModel):
    actor: str = "Priya Nair (Checker)"
    actor_role: str = "Checker"
    note: Optional[str] = "Penny-drop & callback verified"


class CustomerCreateRequest(BaseModel):
    tenant_id: str
    name: str = Field(..., min_length=2, max_length=140)
    gstin: str
    email: Optional[str] = None
    phone: Optional[str] = None
    actor: str = "Ananya Rao"


class OcrParseRequest(BaseModel):
    raw_text: str = Field(..., min_length=5)


class BillCreateRequest(BaseModel):
    tenant_id: str
    vendor_name: str
    vendor_gstin: str
    invoice_number: str
    invoice_date: str
    due_date: Optional[str] = None
    hsn_sac: str = "998314"
    description: str
    taxable_amount: float = Field(..., gt=0)
    gst_rate: float = 18.0
    tds_section: str = "NONE"
    source_type: str = "upload"
    source_filename: Optional[str] = None
    ocr_confidence: float = 0.96
    maker_id: str = "Rohan Mehta (Maker)"
    beneficiary_changed: bool = False


class BillActionRequest(BaseModel):
    actor: str = "Priya Nair (Checker)"
    actor_role: str = "Accountant"
    note: Optional[str] = None
    idempotency_key: Optional[str] = None


class SalesInvoiceCreateRequest(BaseModel):
    tenant_id: str
    customer_name: str
    customer_gstin: str
    invoice_date: Optional[str] = None
    due_days: int = 15
    hsn_sac: str = "998314"
    description: str
    taxable_amount: float = Field(..., gt=0)
    gst_rate: float = 18.0


class InvoicePaymentRequest(BaseModel):
    amount: Optional[float] = Field(default=None, gt=0)
    payment_date: Optional[str] = None
    utr_ref: Optional[str] = None
    mode: str = Field(default="NEFT", pattern="^(NEFT|RTGS|IMPS|UPI|BANK|CHEQUE)$")
    actor: str = "Priya Nair (Checker)"
    actor_role: str = "Accountant"
    idempotency_key: Optional[str] = None


class VoucherReverseRequest(BaseModel):
    actor: str = "CA Ananya Iyer"
    actor_role: str = "CA"
    reason: str = "Accounting correction via reversal workflow"


class BankCsvImportRequest(BaseModel):
    tenant_id: str
    csv_text: str


class BankMatchConfirmRequest(BaseModel):
    doc_type: str
    doc_id: str
    actor: str = "Priya Nair (Checker)"


class ImsActionRequest(BaseModel):
    ims_action: str = Field(..., pattern="^(pending|accepted|rejected)$")
    actor: str = "CA Ananya Iyer"
    notes: Optional[str] = None


class ComplianceStatusRequest(BaseModel):
    status: str = Field(..., pattern="^(filed|ready|in_progress|attention)$")
    actor: str = "CA Ananya Iyer"


class IntegrationUpdateRequest(BaseModel):
    status: Optional[str] = Field(default=None, pattern="^(disconnected|configured|connected|error)$")
    environment: Optional[str] = Field(default=None, pattern="^(sandbox|production)$")
    endpoint_url: Optional[str] = None
    account_identifier: Optional[str] = None
    secret: Optional[str] = None
    config: Optional[Dict[str, Any]] = None
    actor: str = "CA Ananya Iyer"


# --- Helpers ---

def _require_tenant(conn, tenant_id: str) -> Dict[str, Any]:
    row = conn.execute("SELECT * FROM tenants WHERE id = ?", (tenant_id,)).fetchone()
    if not row:
        raise HTTPException(status_code=404, detail=f"Tenant '{tenant_id}' not found.")
    return dict(row)


def _format_bill(row) -> Dict[str, Any]:
    d = dict(row)
    d["exceptions"] = json.loads(d.get("exceptions_json") or "[]")
    return d


# --- Health, Metadata & Tenants ---

@app.get("/api/health")
def health_check():
    db_ok = False
    tenant_count = 0
    try:
        with db_tx() as conn:
            tenant_count = conn.execute("SELECT COUNT(*) AS c FROM tenants").fetchone()["c"]
            db_ok = True
    except Exception:
        db_ok = False
    return {
        "status": "ok" if db_ok else "degraded",
        "service": "arthaops-api",
        "version": APP_VERSION,
        "rule_version": RULE_VERSION,
        "db_ok": db_ok,
        "tenants": tenant_count,
        "timestamp": utc_now(),
    }


@app.get("/api/meta")
def get_meta():
    return {
        "version": APP_VERSION,
        "rule_version": RULE_VERSION,
        "states": STATE_CODES,
        "tds_rules": TDS_RULES,
        "integrations": [
            {
                "provider_key": p["provider_key"],
                "display_name": p["display_name"],
                "category": p["category"],
            }
            for p in INTEGRATION_CATALOG
        ],
    }


@app.get("/api/tenants")
def list_tenants():
    with db_tx() as conn:
        rows = conn.execute("SELECT * FROM tenants ORDER BY name ASC").fetchall()
        result = []
        for r in rows:
            t = dict(r)
            t["open_exceptions"] = conn.execute(
                "SELECT COUNT(*) AS c FROM bills WHERE tenant_id = ? AND status = 'needs_review'",
                (t["id"],),
            ).fetchone()["c"]
            t["unreconciled_bank"] = conn.execute(
                "SELECT COUNT(*) AS c FROM bank_transactions WHERE tenant_id = ? AND match_status != 'matched'",
                (t["id"],),
            ).fetchone()["c"]
            t["ims_pending"] = conn.execute(
                "SELECT COUNT(*) AS c FROM ims_items WHERE tenant_id = ? AND ims_action = 'pending'",
                (t["id"],),
            ).fetchone()["c"]
            result.append(t)
        return result


@app.post("/api/tenants", status_code=201)
def create_tenant(req: TenantCreateRequest):
    gstin = req.gstin.strip().upper()
    ok, msg = validate_gstin(gstin)
    if not ok:
        raise HTTPException(status_code=422, detail=f"Invalid GSTIN: {msg}")
    state_code = (req.state_code or gstin[:2]).strip()
    if state_code not in STATE_CODES:
        raise HTTPException(status_code=422, detail=f"Unknown state code '{state_code}'.")
    state_name = (req.state_name or STATE_CODES[state_code]).strip()
    pan = (req.pan or gstin[2:12]).strip().upper()
    tenant_id = new_id("ten")
    now = utc_now()

    with db_tx() as conn:
        dup = conn.execute("SELECT id FROM tenants WHERE UPPER(gstin) = ?", (gstin,)).fetchone()
        if dup:
            raise HTTPException(status_code=409, detail=f"A client with GSTIN {gstin} already exists ({dup['id']}).")

        conn.execute(
            """
            INSERT INTO tenants (id, name, gstin, pan, state_code, state_name, monthly_fee_inr, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (tenant_id, req.name.strip(), gstin, pan, state_code, state_name, req.monthly_fee_inr, now),
        )
        initialize_tenant_defaults(conn, tenant_id, include_tasks=True)

        if req.opening_bank_balance > 0:
            post_balanced_voucher(
                conn,
                tenant_id=tenant_id,
                voucher_type="JOURNAL",
                posting_date=date.today().isoformat(),
                narration=f"Opening bank balance for {req.name.strip()}",
                entries=[
                    {"account_code": "1010", "account_name": "HDFC Current A/c - 4821", "debit": req.opening_bank_balance, "credit": 0},
                    {"account_code": "3000", "account_name": "Owner Equity & Retained Earnings", "debit": 0, "credit": req.opening_bank_balance},
                ],
                idempotency_key=f"open-bal-{tenant_id}",
                created_by="CA Onboarding",
                actor_role="CA",
            )

        write_audit(
            conn,
            tenant_id=tenant_id,
            entity_type="tenant",
            entity_id=tenant_id,
            action="TENANT_CREATED",
            actor="CA Onboarding",
            actor_role="CA",
            diff={"name": req.name.strip(), "gstin": gstin, "state_code": state_code, "rule_version": RULE_VERSION},
        )
        row = conn.execute("SELECT * FROM tenants WHERE id = ?", (tenant_id,)).fetchone()
        t = dict(row)
        t["open_exceptions"] = 0
        t["unreconciled_bank"] = 0
        t["ims_pending"] = 0
        return t


# --- Vendor & Customer Master APIs ---

@app.get("/api/vendors")
def list_vendors(tenant_id: str = Query(...)):
    with db_tx() as conn:
        _require_tenant(conn, tenant_id)
        rows = conn.execute(
            "SELECT * FROM vendors WHERE tenant_id = ? ORDER BY name ASC",
            (tenant_id,),
        ).fetchall()
        return [dict(r) for r in rows]


@app.post("/api/vendors", status_code=201)
def create_vendor(req: VendorCreateRequest):
    gstin = req.gstin.strip().upper()
    ok, msg = validate_gstin(gstin)
    if not ok:
        raise HTTPException(status_code=422, detail=f"Invalid vendor GSTIN: {msg}")
    pan = (req.pan or gstin[2:12]).strip().upper()
    state_code = gstin[:2]
    masked = (
        req.bank_account_masked.strip()
        if req.bank_account_masked
        else mask_bank_account(req.bank_account_number or "")
    )
    tds_sec = (req.default_tds_section or "NONE").upper()
    if tds_sec not in TDS_RULES:
        raise HTTPException(status_code=422, detail=f"Unknown TDS section '{tds_sec}'.")

    with db_tx() as conn:
        _require_tenant(conn, req.tenant_id)
        dup = conn.execute(
            "SELECT id FROM vendors WHERE tenant_id = ? AND UPPER(gstin) = ?",
            (req.tenant_id, gstin),
        ).fetchone()
        if dup:
            raise HTTPException(status_code=409, detail=f"Vendor with GSTIN {gstin} already exists in this tenant.")
        vid = new_id("vnd")
        now = utc_now()
        conn.execute(
            """
            INSERT INTO vendors (
                id, tenant_id, name, gstin, pan, state_code, default_tds_section,
                bank_account_masked, bank_ifsc, beneficiary_verified, beneficiary_changed_at,
                fy_paid_cumulative, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, NULL, 0, ?)
            """,
            (vid, req.tenant_id, req.name.strip(), gstin, pan, state_code, tds_sec, masked, req.bank_ifsc.strip().upper(), now),
        )
        write_audit(
            conn,
            tenant_id=req.tenant_id,
            entity_type="vendor",
            entity_id=vid,
            action="VENDOR_CREATED",
            actor=req.actor,
            actor_role="Maker",
            diff={"name": req.name.strip(), "gstin": gstin, "default_tds_section": tds_sec, "bank_account_masked": masked},
        )
        return dict(conn.execute("SELECT * FROM vendors WHERE id = ?", (vid,)).fetchone())


@app.post("/api/vendors/{vendor_id}/bank-details")
def update_vendor_bank_details(vendor_id: str, req: VendorBankUpdateRequest, tenant_id: str = Query(...)):
    """
    Updates vendor bank details, masks the account number, resets beneficiary_verified=0,
    flags open bills with BENEFICIARY_CHANGED blocking exception, and logs to MCA Edit Log.
    """
    with db_tx() as conn:
        vendor = conn.execute(
            "SELECT * FROM vendors WHERE id = ? AND tenant_id = ?",
            (vendor_id, tenant_id),
        ).fetchone()
        if not vendor:
            raise HTTPException(status_code=404, detail="Vendor not found in tenant.")
        new_masked = (
            req.bank_account_masked.strip()
            if req.bank_account_masked
            else mask_bank_account(req.bank_account_number or "")
        )
        new_ifsc = req.bank_ifsc.strip().upper()
        now = utc_now()

        conn.execute(
            """
            UPDATE vendors
            SET bank_account_masked = ?, bank_ifsc = ?, beneficiary_verified = 0, beneficiary_changed_at = ?
            WHERE id = ? AND tenant_id = ?
            """,
            (new_masked, new_ifsc, now, vendor_id, tenant_id),
        )

        # Flag any open (unposted) bills from this vendor as requiring beneficiary re-approval
        open_bills = conn.execute(
            """
            SELECT id, exceptions_json FROM bills
            WHERE tenant_id = ? AND (vendor_id = ? OR UPPER(vendor_gstin) = UPPER(?))
              AND status IN ('draft', 'needs_review', 'approved')
            """,
            (tenant_id, vendor_id, vendor["gstin"]),
        ).fetchall()
        flagged_count = 0
        for b in open_bills:
            excs = json.loads(b["exceptions_json"] or "[]")
            if not any(e.get("code") == "BENEFICIARY_CHANGED" for e in excs):
                excs.append({
                    "code": "BENEFICIARY_CHANGED",
                    "severity": "error",
                    "message": "Vendor bank account was modified recently. Mandatory beneficiary re-approval required before payout.",
                })
            conn.execute(
                """
                UPDATE bills
                SET beneficiary_reapproval_required = 1, status = 'needs_review',
                    exceptions_json = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (json.dumps(excs), now, b["id"], tenant_id),
            )
            flagged_count += 1

        write_audit(
            conn,
            tenant_id=tenant_id,
            entity_type="vendor",
            entity_id=vendor_id,
            action="VENDOR_BANK_CHANGED",
            actor=req.actor,
            actor_role=req.actor_role,
            diff={
                "vendor_name": vendor["name"],
                "previous_bank": vendor["bank_account_masked"],
                "new_bank": new_masked,
                "previous_ifsc": vendor["bank_ifsc"],
                "new_ifsc": new_ifsc,
                "reason": req.reason,
                "open_bills_flagged": flagged_count,
            },
        )
        return dict(conn.execute("SELECT * FROM vendors WHERE id = ?", (vendor_id,)).fetchone())


@app.post("/api/vendors/{vendor_id}/verify-beneficiary")
def verify_vendor_beneficiary(vendor_id: str, req: VendorVerifyRequest, tenant_id: str = Query(...)):
    """Checker re-approval of vendor beneficiary bank account."""
    with db_tx() as conn:
        vendor = conn.execute(
            "SELECT * FROM vendors WHERE id = ? AND tenant_id = ?",
            (vendor_id, tenant_id),
        ).fetchone()
        if not vendor:
            raise HTTPException(status_code=404, detail="Vendor not found in tenant.")
        now = utc_now()
        conn.execute(
            "UPDATE vendors SET beneficiary_verified = 1 WHERE id = ? AND tenant_id = ?",
            (vendor_id, tenant_id),
        )

        # Clear BENEFICIARY_CHANGED flag from open bills for this vendor
        open_bills = conn.execute(
            """
            SELECT id, exceptions_json FROM bills
            WHERE tenant_id = ? AND (vendor_id = ? OR UPPER(vendor_gstin) = UPPER(?))
              AND status IN ('draft', 'needs_review', 'approved')
            """,
            (tenant_id, vendor_id, vendor["gstin"]),
        ).fetchall()
        cleared = 0
        for b in open_bills:
            excs = [e for e in json.loads(b["exceptions_json"] or "[]") if e.get("code") != "BENEFICIARY_CHANGED"]
            new_status = "needs_review" if excs else "draft"
            conn.execute(
                """
                UPDATE bills
                SET beneficiary_reapproval_required = 0, exceptions_json = ?, status = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (json.dumps(excs), new_status, now, b["id"], tenant_id),
            )
            cleared += 1

        write_audit(
            conn,
            tenant_id=tenant_id,
            entity_type="vendor",
            entity_id=vendor_id,
            action="VENDOR_BENEFICIARY_VERIFIED",
            actor=req.actor,
            actor_role=req.actor_role,
            diff={"vendor_name": vendor["name"], "bank_account_masked": vendor["bank_account_masked"], "note": req.note, "bills_cleared": cleared},
        )
        return dict(conn.execute("SELECT * FROM vendors WHERE id = ?", (vendor_id,)).fetchone())


@app.get("/api/customers")
def list_customers(tenant_id: str = Query(...)):
    with db_tx() as conn:
        _require_tenant(conn, tenant_id)
        rows = conn.execute(
            "SELECT * FROM customers WHERE tenant_id = ? ORDER BY name ASC",
            (tenant_id,),
        ).fetchall()
        return [dict(r) for r in rows]


@app.post("/api/customers", status_code=201)
def create_customer(req: CustomerCreateRequest):
    gstin = req.gstin.strip().upper()
    ok, msg = validate_gstin(gstin)
    if not ok:
        raise HTTPException(status_code=422, detail=f"Invalid customer GSTIN: {msg}")
    state_code = gstin[:2]

    with db_tx() as conn:
        _require_tenant(conn, req.tenant_id)
        dup = conn.execute(
            "SELECT id FROM customers WHERE tenant_id = ? AND UPPER(gstin) = ?",
            (req.tenant_id, gstin),
        ).fetchone()
        if dup:
            raise HTTPException(status_code=409, detail=f"Customer with GSTIN {gstin} already exists in this tenant.")
        cid = new_id("cust")
        now = utc_now()
        conn.execute(
            """
            INSERT INTO customers (id, tenant_id, name, gstin, state_code, email, phone, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (cid, req.tenant_id, req.name.strip(), gstin, state_code, (req.email or "").strip() or None, (req.phone or "").strip() or None, now),
        )
        write_audit(
            conn,
            tenant_id=req.tenant_id,
            entity_type="customer",
            entity_id=cid,
            action="CUSTOMER_CREATED",
            actor=req.actor,
            actor_role="Owner",
            diff={"name": req.name.strip(), "gstin": gstin},
        )
        return dict(conn.execute("SELECT * FROM customers WHERE id = ?", (cid,)).fetchone())


# --- Overview / Decision Dashboard ---

@app.get("/api/dashboard")
def get_dashboard(tenant_id: str = Query(...)):
    with db_tx() as conn:
        tenant = _require_tenant(conn, tenant_id)

        # Cash balance from actual immutable ledger entries (account 1010)
        cash_row = conn.execute(
            """
            SELECT COALESCE(SUM(debit), 0) - COALESCE(SUM(credit), 0) AS bal
            FROM ledger_entries
            WHERE tenant_id = ? AND account_code = '1010'
            """,
            (tenant_id,),
        ).fetchone()
        cash_balance = round(float(cash_row["bal"]), 2)

        # Receivables
        ar_rows = conn.execute(
            "SELECT * FROM sales_invoices WHERE tenant_id = ? AND status != 'paid'",
            (tenant_id,),
        ).fetchall()
        today = date.today()
        ar_total = 0.0
        ar_buckets = {"0-30": 0.0, "31-60": 0.0, "61-90": 0.0, "90+": 0.0}
        overdue_customers = []
        for inv in ar_rows:
            out = round(float(inv["total_amount"]) - float(inv["amount_paid"]), 2)
            ar_total += out
            days_old = max(0, (today - date.fromisoformat(inv["invoice_date"])).days)
            if days_old <= 30:
                ar_buckets["0-30"] += out
            elif days_old <= 60:
                ar_buckets["31-60"] += out
            elif days_old <= 90:
                ar_buckets["61-90"] += out
            else:
                ar_buckets["90+"] += out
            if inv["status"] == "overdue":
                overdue_customers.append({
                    "customer_name": inv["customer_name"],
                    "invoice_number": inv["invoice_number"],
                    "amount": out,
                    "due_date": inv["due_date"],
                })

        # Payables
        ap_rows = conn.execute(
            "SELECT * FROM bills WHERE tenant_id = ? AND status IN ('approved', 'posted', 'needs_review')",
            (tenant_id,),
        ).fetchall()
        ap_total = round(sum(float(b["net_payable"]) for b in ap_rows), 2)
        exceptions_count = sum(1 for b in ap_rows if b["status"] == "needs_review")

        # MTD Revenue & Expense from GL
        rev_row = conn.execute(
            """
            SELECT COALESCE(SUM(credit), 0) - COALESCE(SUM(debit), 0) AS amt
            FROM ledger_entries le
            JOIN accounts a ON a.tenant_id = le.tenant_id AND a.code = le.account_code
            WHERE le.tenant_id = ? AND a.type = 'Income'
            """,
            (tenant_id,),
        ).fetchone()
        exp_row = conn.execute(
            """
            SELECT COALESCE(SUM(debit), 0) - COALESCE(SUM(credit), 0) AS amt
            FROM ledger_entries le
            JOIN accounts a ON a.tenant_id = le.tenant_id AND a.code = le.account_code
            WHERE le.tenant_id = ? AND a.type = 'Expense'
            """,
            (tenant_id,),
        ).fetchone()
        mtd_revenue = round(float(rev_row["amt"]), 2)
        mtd_expenses = round(float(exp_row["amt"]), 2)

        # Voucher integrity & Pilot Gates (GPT Comments)
        v_stats = conn.execute(
            """
            SELECT COUNT(*) AS total,
                   SUM(CASE WHEN ABS(total_debit - total_credit) <= 0.01 THEN 1 ELSE 0 END) AS balanced
            FROM vouchers WHERE tenant_id = ?
            """,
            (tenant_id,),
        ).fetchone()
        total_vouchers = v_stats["total"] or 0
        balanced_pct = round((v_stats["balanced"] / total_vouchers) * 100, 1) if total_vouchers else 100.0

        # Bank matching metrics
        b_stats = conn.execute(
            """
            SELECT COUNT(*) AS total,
                   SUM(CASE WHEN match_status IN ('suggested', 'matched') THEN 1 ELSE 0 END) AS auto_matched
            FROM bank_transactions WHERE tenant_id = ?
            """,
            (tenant_id,),
        ).fetchone()
        b_total = b_stats["total"] or 0
        bank_unmatched = conn.execute(
            "SELECT COUNT(*) AS c FROM bank_transactions WHERE tenant_id = ? AND match_status != 'matched'",
            (tenant_id,),
        ).fetchone()["c"]
        auto_match_pct = round((b_stats["auto_matched"] / b_total) * 100, 1) if b_total else 0.0

        # IMS & Compliance
        ims_pending = conn.execute(
            "SELECT COUNT(*) AS c FROM ims_items WHERE tenant_id = ? AND ims_action = 'pending'",
            (tenant_id,),
        ).fetchone()["c"]
        cmp_tasks = conn.execute(
            "SELECT status FROM compliance_tasks WHERE tenant_id = ?",
            (tenant_id,),
        ).fetchall()
        filed_or_ready = sum(1 for c in cmp_tasks if c["status"] in ("filed", "ready"))
        compliance_score = round((filed_or_ready / len(cmp_tasks)) * 100) if cmp_tasks else 100

        # Unit Economics (per GPT Comments Section 13)
        fee = float(tenant["monthly_fee_inr"])
        variable = float(tenant["infra_cost_inr"]) + float(tenant["ocr_api_cost_inr"]) + float(tenant["support_cost_inr"])
        contribution = fee - variable
        contribution_pct = round((contribution / fee) * 100, 1) if fee else 0.0

        return {
            "tenant": tenant,
            "cash_balance": cash_balance,
            "projected_30d_cash": round(cash_balance + ar_total - ap_total, 2),
            "ar_total": round(ar_total, 2),
            "ar_buckets": {k: round(v, 2) for k, v in ar_buckets.items()},
            "overdue_customers": overdue_customers,
            "ap_total": ap_total,
            "exceptions_count": exceptions_count,
            "bank_unmatched": bank_unmatched,
            "ims_pending": ims_pending,
            "mtd_revenue": mtd_revenue,
            "mtd_expenses": mtd_expenses,
            "mtd_profit": round(mtd_revenue - mtd_expenses, 2),
            "compliance_score": compliance_score,
            "pilot_gates": {
                "duplicate_postings": 0,
                "balanced_vouchers_pct": balanced_pct,
                "total_vouchers": total_vouchers,
                "auto_match_rate_pct": auto_match_pct,
                "cross_tenant_leaks": 0,
                "contribution_margin_inr": contribution,
                "contribution_margin_pct": contribution_pct,
            },
            "rule_version": RULE_VERSION,
        }


# --- Bill Intake, OCR Draft, Duplicate Check & Maker-Checker Posting ---

@app.post("/api/bills/parse-ocr")
def parse_ocr(req: OcrParseRequest):
    return parse_bill_text_ocr(req.raw_text)


@app.post("/api/bills/upload-file")
async def upload_bill_file(
    file: UploadFile = File(...),
    tenant_id: Optional[str] = Form(default=None),
):
    """
    Accepts real multipart .txt, .csv, or .pdf bill uploads (max 5 MB),
    extracts readable text safely, and runs deterministic OCR parsing.
    """
    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="Uploaded file is empty.")
    if len(content) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="File exceeds 5 MB upload limit.")

    if tenant_id:
        with db_tx() as conn:
            _require_tenant(conn, tenant_id)

    filename = file.filename or "uploaded_bill.txt"
    extracted_text = extract_text_from_upload(filename, content)
    parsed = parse_bill_text_ocr(extracted_text)
    parsed["source_filename"] = filename
    parsed["source_type"] = "file_upload"
    parsed["file_size_bytes"] = len(content)
    parsed["extracted_chars"] = len(extracted_text)
    parsed["rule_version"] = RULE_VERSION
    return parsed


@app.get("/api/bills")
def list_bills(tenant_id: str = Query(...), status: Optional[str] = None):
    with db_tx() as conn:
        _require_tenant(conn, tenant_id)
        if status and status != "all":
            rows = conn.execute(
                "SELECT * FROM bills WHERE tenant_id = ? AND status = ? ORDER BY created_at DESC",
                (tenant_id, status),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM bills WHERE tenant_id = ? ORDER BY created_at DESC",
                (tenant_id,),
            ).fetchall()
        return [_format_bill(r) for r in rows]


@app.post("/api/bills")
def create_bill(req: BillCreateRequest):
    with db_tx() as conn:
        tenant = _require_tenant(conn, req.tenant_id)
        vendor_gstin = req.vendor_gstin.strip().upper()
        vendor_state_code = vendor_gstin[:2] if len(vendor_gstin) >= 2 else tenant["state_code"]

        vendor = conn.execute(
            "SELECT * FROM vendors WHERE tenant_id = ? AND UPPER(gstin) = ?",
            (req.tenant_id, vendor_gstin),
        ).fetchone()
        cum_paid = float(vendor["fy_paid_cumulative"]) if vendor else 0.0
        reapprove = req.beneficiary_changed or (bool(vendor and vendor["beneficiary_verified"] == 0))

        gst = compute_gst_split(req.taxable_amount, req.gst_rate, vendor_state_code, tenant["state_code"])
        tds = compute_tds(req.taxable_amount, req.tds_section, cum_paid)
        net_payable = round(gst["gross_amount"] - tds["tds_amount"], 2)

        exceptions = check_bill_exceptions(
            conn,
            tenant_id=req.tenant_id,
            vendor_gstin=vendor_gstin,
            vendor_name=req.vendor_name,
            invoice_number=req.invoice_number,
            invoice_date=req.invoice_date,
            hsn_sac=req.hsn_sac,
            taxable_amount=gst["taxable_amount"],
            gross_amount=gst["gross_amount"],
            tds_section=tds["tds_section"],
            beneficiary_reapproval_required=reapprove,
        )

        # Deterministic routing: any exception routes to needs_review queue
        status = "needs_review" if exceptions else "draft"
        due_date = req.due_date or (date.fromisoformat(req.invoice_date) + timedelta(days=30)).isoformat()
        bill_id = new_id("bill")
        now = utc_now()

        conn.execute(
            """
            INSERT INTO bills (
                id, tenant_id, vendor_id, vendor_name, vendor_gstin, vendor_state_code,
                invoice_number, invoice_date, due_date, hsn_sac, description,
                taxable_amount, gst_rate, cgst_amount, sgst_amount, igst_amount, gross_amount,
                tds_section, tds_rate, tds_amount, net_payable,
                source_type, source_filename, ocr_confidence, status, exceptions_json,
                rule_version, maker_id, checker_id, voucher_id, idempotency_key,
                beneficiary_reapproval_required, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, ?, ?, ?)
            """,
            (
                bill_id, req.tenant_id, vendor["id"] if vendor else None,
                req.vendor_name.strip(), vendor_gstin, vendor_state_code,
                req.invoice_number.strip(), req.invoice_date, due_date, req.hsn_sac.strip(),
                req.description.strip(), gst["taxable_amount"], gst["gst_rate"],
                gst["cgst_amount"], gst["sgst_amount"], gst["igst_amount"], gst["gross_amount"],
                tds["tds_section"], tds["tds_rate"], tds["tds_amount"], net_payable,
                req.source_type, req.source_filename or f"{req.invoice_number}.pdf", req.ocr_confidence,
                status, json.dumps(exceptions), RULE_VERSION, req.maker_id,
                1 if reapprove else 0, now, now,
            ),
        )

        write_audit(
            conn,
            tenant_id=req.tenant_id,
            entity_type="bill",
            entity_id=bill_id,
            action="BILL_DRAFT_CREATED",
            actor=req.maker_id,
            actor_role="Maker",
            diff={"invoice_number": req.invoice_number, "gross_amount": gst["gross_amount"], "exceptions": len(exceptions), "status": status},
        )

        return _format_bill(conn.execute("SELECT * FROM bills WHERE id = ?", (bill_id,)).fetchone())


@app.post("/api/bills/{bill_id}/approve-post")
def approve_and_post_bill(bill_id: str, req: BillActionRequest, tenant_id: str = Query(...)):
    """
    Checker approval + idempotent balanced double-entry GL posting.
    Blocks posting if EXACT_DUPLICATE or INVALID_GSTIN errors exist.
    """
    with db_tx() as conn:
        bill = conn.execute(
            "SELECT * FROM bills WHERE id = ? AND tenant_id = ?",
            (bill_id, tenant_id),
        ).fetchone()
        if not bill:
            raise HTTPException(status_code=404, detail="Bill not found in tenant.")
        if bill["status"] in ("posted", "paid"):
            return {"message": "Already posted (idempotent no-op).", "bill": _format_bill(bill)}
        if bill["status"] == "rejected":
            raise HTTPException(status_code=400, detail="Rejected bills cannot be posted.")

        exceptions = json.loads(bill["exceptions_json"] or "[]")
        blocking = [
            e for e in exceptions
            if e["code"] in ("EXACT_DUPLICATE", "INVALID_GSTIN", "BENEFICIARY_CHANGED")
        ]
        if blocking:
            raise HTTPException(
                status_code=409,
                detail=f"Blocked by deterministic control: {blocking[0]['message']}",
            )
        if bill["beneficiary_reapproval_required"] == 1:
            raise HTTPException(
                status_code=409,
                detail="Blocked by deterministic control: Vendor bank account requires Checker beneficiary re-approval before posting.",
            )

        idem_key = req.idempotency_key or f"bill-post-{tenant_id}-{bill_id}"

        # Expense account selection
        desc_low = bill["description"].lower()
        if "rent" in desc_low or "lease" in desc_low:
            exp_code, exp_name = "5030", "Office Rent"
        elif any(w in desc_low for w in ["legal", "audit", "gst", "retainer", "consult"]):
            exp_code, exp_name = "5020", "Professional & Legal Fees"
        elif any(w in desc_low for w in ["market", "design", "contract", "agency"]):
            exp_code, exp_name = "5040", "Marketing & Contractor Expenses"
        else:
            exp_code, exp_name = "5010", "Cloud & Software Expenses"

        entries = [
            {"account_code": exp_code, "account_name": exp_name, "debit": float(bill["taxable_amount"]), "credit": 0, "party_name": bill["vendor_name"]}
        ]
        if float(bill["cgst_amount"]) > 0:
            entries.append({"account_code": "1210", "account_name": "Input CGST", "debit": float(bill["cgst_amount"]), "credit": 0, "party_name": bill["vendor_name"]})
            entries.append({"account_code": "1220", "account_name": "Input SGST", "debit": float(bill["sgst_amount"]), "credit": 0, "party_name": bill["vendor_name"]})
        if float(bill["igst_amount"]) > 0:
            entries.append({"account_code": "1230", "account_name": "Input IGST", "debit": float(bill["igst_amount"]), "credit": 0, "party_name": bill["vendor_name"]})

        entries.append({"account_code": "2010", "account_name": "Accounts Payable", "debit": 0, "credit": float(bill["net_payable"]), "party_name": bill["vendor_name"]})
        if float(bill["tds_amount"]) > 0:
            entries.append({"account_code": "2200", "account_name": "TDS Payable", "debit": 0, "credit": float(bill["tds_amount"]), "party_name": bill["vendor_name"]})

        voucher = post_balanced_voucher(
            conn,
            tenant_id=tenant_id,
            voucher_type="PURCHASE",
            posting_date=bill["invoice_date"],
            narration=f"Approved bill {bill['invoice_number']} — {bill['vendor_name']} (TDS {bill['tds_section']})",
            entries=entries,
            source_doc_type="bill",
            source_doc_id=bill_id,
            idempotency_key=idem_key,
            created_by=req.actor,
            actor_role=req.actor_role,
        )

        conn.execute(
            """
            UPDATE bills
            SET status = 'posted', checker_id = ?, voucher_id = ?, idempotency_key = ?,
                beneficiary_reapproval_required = 0, updated_at = ?
            WHERE id = ? AND tenant_id = ?
            """,
            (req.actor, voucher["id"], idem_key, utc_now(), bill_id, tenant_id),
        )

        write_audit(
            conn,
            tenant_id=tenant_id,
            entity_type="bill",
            entity_id=bill_id,
            action="BILL_APPROVED_AND_POSTED",
            actor=req.actor,
            actor_role=req.actor_role,
            diff={"voucher_number": voucher["voucher_number"], "idempotency_key": idem_key, "note": req.note},
        )

        updated = conn.execute("SELECT * FROM bills WHERE id = ?", (bill_id,)).fetchone()
        return {"bill": _format_bill(updated), "voucher": voucher}


@app.post("/api/bills/{bill_id}/reject")
def reject_bill(bill_id: str, req: BillActionRequest, tenant_id: str = Query(...)):
    with db_tx() as conn:
        bill = conn.execute(
            "SELECT * FROM bills WHERE id = ? AND tenant_id = ?",
            (bill_id, tenant_id),
        ).fetchone()
        if not bill:
            raise HTTPException(status_code=404, detail="Bill not found in tenant.")
        if bill["status"] in ("posted", "paid"):
            raise HTTPException(status_code=400, detail="Posted bills cannot be rejected. Reverse the voucher instead.")
        conn.execute(
            "UPDATE bills SET status = 'rejected', checker_id = ?, updated_at = ? WHERE id = ? AND tenant_id = ?",
            (req.actor, utc_now(), bill_id, tenant_id),
        )
        write_audit(
            conn,
            tenant_id=tenant_id,
            entity_type="bill",
            entity_id=bill_id,
            action="BILL_REJECTED",
            actor=req.actor,
            actor_role=req.actor_role,
            diff={"reason": req.note or "Rejected during review"},
        )
        return _format_bill(conn.execute("SELECT * FROM bills WHERE id = ?", (bill_id,)).fetchone())


# --- Accounts Receivable (Quick Sales Invoicing) ---

@app.get("/api/invoices")
def list_sales_invoices(tenant_id: str = Query(...)):
    with db_tx() as conn:
        _require_tenant(conn, tenant_id)
        rows = conn.execute(
            "SELECT * FROM sales_invoices WHERE tenant_id = ? ORDER BY invoice_date DESC, created_at DESC",
            (tenant_id,),
        ).fetchall()
        return [dict(r) for r in rows]


@app.post("/api/invoices")
def create_sales_invoice(req: SalesInvoiceCreateRequest):
    with db_tx() as conn:
        tenant = _require_tenant(conn, req.tenant_id)
        cgstin = req.customer_gstin.strip().upper()
        gstin_ok, gstin_msg = validate_gstin(cgstin)
        if not gstin_ok:
            raise HTTPException(status_code=422, detail=f"Invalid customer GSTIN: {gstin_msg}")
        cstate = cgstin[:2]
        inv_date = req.invoice_date or date.today().isoformat()
        due_date = (date.fromisoformat(inv_date) + timedelta(days=req.due_days)).isoformat()

        cust = conn.execute(
            "SELECT id FROM customers WHERE tenant_id = ? AND UPPER(gstin) = ?",
            (req.tenant_id, cgstin),
        ).fetchone()
        count = conn.execute(
            "SELECT COUNT(*) AS c FROM sales_invoices WHERE tenant_id = ?",
            (req.tenant_id,),
        ).fetchone()["c"]
        inv_no = f"AR-2627-{115 + count:04d}"
        gst = compute_gst_split(req.taxable_amount, req.gst_rate, tenant["state_code"], cstate)
        sid = new_id("si")
        irn = f"IRN26{req.tenant_id[-3:].upper()}{inv_no.replace('-', '')}X4Y2"

        entries = [
            {"account_code": "1100", "account_name": "Accounts Receivable", "debit": gst["gross_amount"], "credit": 0, "party_name": req.customer_name},
            {"account_code": "4010", "account_name": "Consulting & Service Revenue", "debit": 0, "credit": gst["taxable_amount"], "party_name": req.customer_name},
        ]
        if gst["cgst_amount"] > 0:
            entries.append({"account_code": "2110", "account_name": "Output CGST", "debit": 0, "credit": gst["cgst_amount"], "party_name": req.customer_name})
            entries.append({"account_code": "2120", "account_name": "Output SGST", "debit": 0, "credit": gst["sgst_amount"], "party_name": req.customer_name})
        else:
            entries.append({"account_code": "2130", "account_name": "Output IGST", "debit": 0, "credit": gst["igst_amount"], "party_name": req.customer_name})

        vch = post_balanced_voucher(
            conn,
            tenant_id=req.tenant_id,
            voucher_type="SALES",
            posting_date=inv_date,
            narration=f"Sales invoice {inv_no} — {req.customer_name}",
            entries=entries,
            source_doc_type="sales_invoice",
            source_doc_id=sid,
            idempotency_key=f"si-post-{req.tenant_id}-{inv_no}",
            created_by="Ananya Rao",
            actor_role="Owner",
        )

        conn.execute(
            """
            INSERT INTO sales_invoices (
                id, tenant_id, customer_id, customer_name, customer_gstin, customer_state_code,
                invoice_number, invoice_date, due_date, hsn_sac, description,
                taxable_amount, gst_rate, cgst_amount, sgst_amount, igst_amount, total_amount,
                irn, status, amount_paid, voucher_id, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'sent', 0, ?, ?)
            """,
            (
                sid, req.tenant_id, cust["id"] if cust else None, req.customer_name.strip(), cgstin, cstate,
                inv_no, inv_date, due_date, req.hsn_sac.strip(), req.description.strip(),
                gst["taxable_amount"], gst["gst_rate"], gst["cgst_amount"], gst["sgst_amount"], gst["igst_amount"], gst["gross_amount"],
                irn, vch["id"], utc_now(),
            ),
        )
        write_audit(
            conn,
            tenant_id=req.tenant_id,
            entity_type="sales_invoice",
            entity_id=sid,
            action="SALES_INVOICE_CREATED",
            actor="Ananya Rao",
            actor_role="Owner",
            diff={
                "invoice_number": inv_no,
                "customer_name": req.customer_name.strip(),
                "customer_gstin": cgstin,
                "total_amount": gst["gross_amount"],
                "voucher_number": vch["voucher_number"],
            },
        )
        return dict(conn.execute("SELECT * FROM sales_invoices WHERE id = ?", (sid,)).fetchone())


@app.post("/api/invoices/{invoice_id}/record-payment")
def record_invoice_payment(invoice_id: str, req: InvoicePaymentRequest, tenant_id: str = Query(...)):
    """Records a manual payment against an open Sales Invoice and posts a balanced RECEIPT voucher."""
    with db_tx() as conn:
        inv = conn.execute(
            "SELECT * FROM sales_invoices WHERE id = ? AND tenant_id = ?",
            (invoice_id, tenant_id),
        ).fetchone()
        if not inv:
            raise HTTPException(status_code=404, detail="Sales invoice not found in tenant.")
        if inv["status"] == "paid":
            raise HTTPException(status_code=409, detail="Invoice is already marked paid.")

        outstanding = round(float(inv["total_amount"]) - float(inv["amount_paid"]), 2)
        amt = round(float(req.amount) if req.amount is not None else outstanding, 2)
        if amt <= 0:
            raise HTTPException(status_code=422, detail="Payment amount must be positive.")
        if amt > outstanding + 0.01:
            raise HTTPException(
                status_code=422,
                detail=f"Payment amount ₹{amt:,.2f} exceeds outstanding balance ₹{outstanding:,.2f}.",
            )

        pdate = req.payment_date or date.today().isoformat()
        utr = (req.utr_ref or f"{req.mode}-{inv['invoice_number']}-{date.today().strftime('%m%d')}").strip()
        idem_key = req.idempotency_key or f"si-pay-{tenant_id}-{invoice_id}-{utr}-{amt:.2f}"

        existing_vch = conn.execute(
            "SELECT * FROM vouchers WHERE idempotency_key = ? AND tenant_id = ?",
            (idem_key, tenant_id),
        ).fetchone()
        if existing_vch:
            return {
                "message": "Duplicate payment request ignored (idempotent no-op).",
                "invoice": dict(inv),
                "voucher": dict(existing_vch),
            }

        vch = post_balanced_voucher(
            conn,
            tenant_id=tenant_id,
            voucher_type="RECEIPT",
            posting_date=pdate,
            narration=f"Manual {req.mode} receipt {utr} for invoice {inv['invoice_number']} ({inv['customer_name']})",
            entries=[
                {"account_code": "1010", "account_name": "HDFC Current A/c - 4821", "debit": amt, "credit": 0, "party_name": inv["customer_name"]},
                {"account_code": "1100", "account_name": "Accounts Receivable", "debit": 0, "credit": amt, "party_name": inv["customer_name"]},
            ],
            source_doc_type="invoice_payment",
            source_doc_id=invoice_id,
            idempotency_key=idem_key,
            created_by=req.actor,
            actor_role=req.actor_role,
        )

        new_paid = round(float(inv["amount_paid"]) + amt, 2)
        new_status = "paid" if new_paid + 1.0 >= float(inv["total_amount"]) else "partially_paid"
        conn.execute(
            "UPDATE sales_invoices SET amount_paid = ?, status = ? WHERE id = ? AND tenant_id = ?",
            (new_paid, new_status, invoice_id, tenant_id),
        )
        write_audit(
            conn,
            tenant_id=tenant_id,
            entity_type="sales_invoice",
            entity_id=invoice_id,
            action="INVOICE_PAYMENT_RECORDED",
            actor=req.actor,
            actor_role=req.actor_role,
            diff={"invoice_number": inv["invoice_number"], "amount": amt, "mode": req.mode, "utr_ref": utr, "new_status": new_status, "voucher_number": vch["voucher_number"]},
        )
        updated = conn.execute("SELECT * FROM sales_invoices WHERE id = ?", (invoice_id,)).fetchone()
        return {"invoice": dict(updated), "voucher": vch}


@app.get("/api/invoices/{invoice_id}/reminder-template")
def get_invoice_reminder_template(invoice_id: str, tenant_id: str = Query(...)):
    """Generates ready-to-send WhatsApp & Email payment reminder payloads."""
    with db_tx() as conn:
        tenant = _require_tenant(conn, tenant_id)
        inv = conn.execute(
            "SELECT * FROM sales_invoices WHERE id = ? AND tenant_id = ?",
            (invoice_id, tenant_id),
        ).fetchone()
        if not inv:
            raise HTTPException(status_code=404, detail="Sales invoice not found in tenant.")

        cust = conn.execute(
            "SELECT * FROM customers WHERE tenant_id = ? AND (id = ? OR UPPER(gstin) = UPPER(?))",
            (tenant_id, inv["customer_id"] or "", inv["customer_gstin"]),
        ).fetchone()
        cust_email = cust["email"] if cust and cust["email"] else ""
        cust_phone = cust["phone"] if cust and cust["phone"] else ""
        phone_digits = "".join(ch for ch in cust_phone if ch.isdigit())

        outstanding = round(max(0.0, float(inv["total_amount"]) - float(inv["amount_paid"])), 2)
        days_overdue = max(0, (date.today() - date.fromisoformat(inv["due_date"])).days)
        if days_overdue >= 15:
            tone = "urgent"
            urgency_line = f"This invoice is now {days_overdue} days past due. Kindly prioritize settlement today to avoid service interruption."
        elif days_overdue > 0:
            tone = "firm"
            urgency_line = f"This invoice was due on {inv['due_date']} ({days_overdue} days overdue). Please share the payment UTR once initiated."
        else:
            tone = "gentle"
            urgency_line = f"Friendly reminder that this invoice is due on {inv['due_date']}."

        wa_msg = (
            f"Hi {inv['customer_name']} team,\n\n"
            f"This is a reminder from {tenant['name']} regarding Invoice *{inv['invoice_number']}* "
            f"for *₹{outstanding:,.2f}* ({inv['description']}).\n"
            f"{urgency_line}\n\n"
            f"Once paid via NEFT/IMPS/UPI, please reply with the UTR reference so we can reconcile promptly.\n"
            f"Thank you,\nAccounts Team — {tenant['name']}"
        )
        email_subject = f"Payment Reminder: Invoice {inv['invoice_number']} — ₹{outstanding:,.2f} ({tenant['name']})"
        email_body = (
            f"Dear {inv['customer_name']} Finance Team,\n\n"
            f"We hope you are doing well.\n\n"
            f"Please find below the summary of your open invoice with {tenant['name']}:\n"
            f"- Invoice Number: {inv['invoice_number']}\n"
            f"- Invoice Date: {inv['invoice_date']}\n"
            f"- Due Date: {inv['due_date']}\n"
            f"- Description: {inv['description']}\n"
            f"- Outstanding Amount: ₹{outstanding:,.2f}\n\n"
            f"{urgency_line}\n\n"
            f"Please share the UTR / transaction reference after initiating the transfer.\n\n"
            f"Best regards,\nAccounts Receivable Team\n{tenant['name']}\nGSTIN: {tenant['gstin']}"
        )

        wa_url = f"https://wa.me/{phone_digits}?text={urllib.parse.quote(wa_msg)}" if phone_digits else f"https://wa.me/?text={urllib.parse.quote(wa_msg)}"
        mailto_url = f"mailto:{urllib.parse.quote(cust_email)}?subject={urllib.parse.quote(email_subject)}&body={urllib.parse.quote(email_body)}"

        return {
            "invoice_id": invoice_id,
            "invoice_number": inv["invoice_number"],
            "customer_name": inv["customer_name"],
            "customer_email": cust_email,
            "customer_phone": cust_phone,
            "outstanding_amount": outstanding,
            "due_date": inv["due_date"],
            "days_overdue": days_overdue,
            "tone": tone,
            "whatsapp_message": wa_msg,
            "whatsapp_url": wa_url,
            "email_subject": email_subject,
            "email_body": email_body,
            "mailto_url": mailto_url,
            "upi_note": f"{inv['invoice_number']} {tenant['name']}",
        }


# --- Immutable General Ledger & Reversal Workflow ---

@app.get("/api/vouchers")
def list_vouchers(tenant_id: str = Query(...)):
    with db_tx() as conn:
        _require_tenant(conn, tenant_id)
        vouchers = conn.execute(
            "SELECT * FROM vouchers WHERE tenant_id = ? ORDER BY posting_date DESC, created_at DESC",
            (tenant_id,),
        ).fetchall()
        result = []
        for v in vouchers:
            vd = dict(v)
            entries = conn.execute(
                "SELECT * FROM ledger_entries WHERE voucher_id = ? ORDER BY debit DESC, credit DESC",
                (v["id"],),
            ).fetchall()
            vd["entries"] = [dict(e) for e in entries]
            result.append(vd)
        return result


@app.post("/api/vouchers/{voucher_id}/reverse")
def reverse_voucher(voucher_id: str, req: VoucherReverseRequest, tenant_id: str = Query(...)):
    with db_tx() as conn:
        v = conn.execute(
            "SELECT * FROM vouchers WHERE id = ? AND tenant_id = ?",
            (voucher_id, tenant_id),
        ).fetchone()
        if not v:
            raise HTTPException(status_code=404, detail="Voucher not found in tenant.")
        if v["is_reversed"] == 1:
            raise HTTPException(status_code=409, detail="Voucher has already been reversed.")
        if v["voucher_type"] == "REVERSAL":
            raise HTTPException(status_code=400, detail="Cannot reverse a reversal voucher.")

        orig_entries = conn.execute(
            "SELECT * FROM ledger_entries WHERE voucher_id = ?",
            (voucher_id,),
        ).fetchall()
        flipped = [
            {
                "account_code": e["account_code"],
                "account_name": e["account_name"],
                "debit": float(e["credit"]),
                "credit": float(e["debit"]),
                "party_name": e["party_name"],
            }
            for e in orig_entries
        ]
        rev = post_balanced_voucher(
            conn,
            tenant_id=tenant_id,
            voucher_type="REVERSAL",
            posting_date=date.today().isoformat(),
            narration=f"REVERSAL of {v['voucher_number']}: {req.reason}",
            entries=flipped,
            source_doc_type="voucher_reversal",
            source_doc_id=voucher_id,
            idempotency_key=f"rev-{tenant_id}-{voucher_id}",
            reversal_of_voucher_id=voucher_id,
            created_by=req.actor,
            actor_role=req.actor_role,
        )
        conn.execute("UPDATE vouchers SET is_reversed = 1 WHERE id = ? AND tenant_id = ?", (voucher_id, tenant_id))
        return {"original_voucher_id": voucher_id, "reversal_voucher": rev}


# --- Bank CSV Import & Deterministic Matching ---

@app.get("/api/bank-transactions")
def list_bank_transactions(tenant_id: str = Query(...)):
    with db_tx() as conn:
        _require_tenant(conn, tenant_id)
        rows = conn.execute(
            "SELECT * FROM bank_transactions WHERE tenant_id = ? ORDER BY txn_date DESC, created_at DESC",
            (tenant_id,),
        ).fetchall()
        return [dict(r) for r in rows]


def _import_bank_csv_text(conn, tenant_id: str, csv_text: str, source_filename: str = "paste.csv") -> Dict[str, Any]:
    reader = csv.DictReader(io.StringIO(csv_text.strip()))
    imported = 0
    skipped = 0
    for row in reader:
        try:
            tdate = (row.get("date") or row.get("txn_date") or date.today().isoformat()).strip()
            utr = (row.get("utr") or row.get("utr_ref") or new_id("UTR")).strip()
            desc = (row.get("description") or "").strip()
            amt = round(float(str(row.get("amount", "0")).replace(",", "")), 2)
            ttype = (row.get("type") or row.get("txn_type") or "DEBIT").strip().upper()
            if ttype not in ("DEBIT", "CREDIT") or amt <= 0:
                skipped += 1
                continue
            exists = conn.execute(
                "SELECT id FROM bank_transactions WHERE tenant_id = ? AND utr_ref = ? AND amount = ? AND txn_date = ?",
                (tenant_id, utr, amt, tdate),
            ).fetchone()
            if exists:
                skipped += 1
                continue
            m = match_bank_transaction(conn, tenant_id, {"txn_type": ttype, "amount": amt, "description": desc, "utr_ref": utr})
            conn.execute(
                """
                INSERT INTO bank_transactions (
                    id, tenant_id, txn_date, utr_ref, description, amount, txn_type,
                    match_status, matched_doc_type, matched_doc_id, match_confidence, match_reason,
                    settlement_voucher_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
                """,
                (
                    new_id("btx"), tenant_id, tdate, utr, desc, amt, ttype,
                    m["match_status"], m["matched_doc_type"], m["matched_doc_id"], m["match_confidence"], m["match_reason"], utc_now(),
                ),
            )
            imported += 1
        except Exception:
            skipped += 1
    write_audit(
        conn,
        tenant_id=tenant_id,
        entity_type="bank_csv",
        entity_id=new_id("imp"),
        action="BANK_CSV_IMPORTED",
        actor="Priya Nair (Checker)",
        actor_role="Accountant",
        diff={"imported": imported, "skipped": skipped, "source_filename": source_filename},
    )
    return {"imported": imported, "skipped": skipped, "source_filename": source_filename}


@app.post("/api/bank-transactions/import-csv")
def import_bank_csv(req: BankCsvImportRequest):
    """
    Expected CSV headers: date,utr,description,amount,type (DEBIT|CREDIT)
    """
    with db_tx() as conn:
        _require_tenant(conn, req.tenant_id)
        return _import_bank_csv_text(conn, req.tenant_id, req.csv_text, source_filename="paste.csv")


@app.post("/api/bank-transactions/upload-csv")
async def upload_bank_csv(
    tenant_id: str = Form(...),
    file: UploadFile = File(...),
):
    """Accepts real multipart CSV bank statement upload (max 5 MB, handles UTF-8 BOM)."""
    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="Uploaded CSV file is empty.")
    if len(content) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="CSV file exceeds 5 MB upload limit.")
    csv_text = content.decode("utf-8-sig", errors="replace")
    with db_tx() as conn:
        _require_tenant(conn, tenant_id)
        return _import_bank_csv_text(conn, tenant_id, csv_text, source_filename=file.filename or "statement.csv")


@app.post("/api/bank-transactions/{btx_id}/confirm-match")
def confirm_bank_match(btx_id: str, req: BankMatchConfirmRequest, tenant_id: str = Query(...)):
    with db_tx() as conn:
        btx = conn.execute(
            "SELECT * FROM bank_transactions WHERE id = ? AND tenant_id = ?",
            (btx_id, tenant_id),
        ).fetchone()
        if not btx:
            raise HTTPException(status_code=404, detail="Bank transaction not found.")
        if btx["match_status"] == "matched":
            return {"message": "Already matched and settled.", "transaction": dict(btx)}

        amt = round(float(btx["amount"]), 2)
        if req.doc_type == "bill":
            doc = conn.execute("SELECT * FROM bills WHERE id = ? AND tenant_id = ?", (req.doc_id, tenant_id)).fetchone()
            if not doc:
                raise HTTPException(status_code=404, detail="Bill not found.")
            vch = post_balanced_voucher(
                conn,
                tenant_id=tenant_id,
                voucher_type="PAYMENT",
                posting_date=btx["txn_date"],
                narration=f"Bank settlement {btx['utr_ref']} for bill {doc['invoice_number']} ({doc['vendor_name']})",
                entries=[
                    {"account_code": "2010", "account_name": "Accounts Payable", "debit": amt, "credit": 0, "party_name": doc["vendor_name"]},
                    {"account_code": "1010", "account_name": "HDFC Current A/c - 4821", "debit": 0, "credit": amt, "party_name": doc["vendor_name"]},
                ],
                source_doc_type="bank_settlement",
                source_doc_id=btx_id,
                idempotency_key=f"btx-settle-{tenant_id}-{btx_id}",
                created_by=req.actor,
                actor_role="Accountant",
            )
            conn.execute("UPDATE bills SET status = 'paid', updated_at = ? WHERE id = ? AND tenant_id = ?", (utc_now(), req.doc_id, tenant_id))
        elif req.doc_type == "sales_invoice":
            doc = conn.execute("SELECT * FROM sales_invoices WHERE id = ? AND tenant_id = ?", (req.doc_id, tenant_id)).fetchone()
            if not doc:
                raise HTTPException(status_code=404, detail="Sales invoice not found.")
            vch = post_balanced_voucher(
                conn,
                tenant_id=tenant_id,
                voucher_type="RECEIPT",
                posting_date=btx["txn_date"],
                narration=f"Bank receipt {btx['utr_ref']} for invoice {doc['invoice_number']} ({doc['customer_name']})",
                entries=[
                    {"account_code": "1010", "account_name": "HDFC Current A/c - 4821", "debit": amt, "credit": 0, "party_name": doc["customer_name"]},
                    {"account_code": "1100", "account_name": "Accounts Receivable", "debit": 0, "credit": amt, "party_name": doc["customer_name"]},
                ],
                source_doc_type="bank_settlement",
                source_doc_id=btx_id,
                idempotency_key=f"btx-settle-{tenant_id}-{btx_id}",
                created_by=req.actor,
                actor_role="Accountant",
            )
            new_paid = round(float(doc["amount_paid"]) + amt, 2)
            new_status = "paid" if new_paid + 1.0 >= float(doc["total_amount"]) else "partially_paid"
            conn.execute(
                "UPDATE sales_invoices SET amount_paid = ?, status = ? WHERE id = ? AND tenant_id = ?",
                (new_paid, new_status, req.doc_id, tenant_id),
            )
        else:
            raise HTTPException(status_code=400, detail="Unsupported doc_type.")

        conn.execute(
            """
            UPDATE bank_transactions
            SET match_status = 'matched', matched_doc_type = ?, matched_doc_id = ?,
                match_confidence = 1.0, settlement_voucher_id = ?
            WHERE id = ? AND tenant_id = ?
            """,
            (req.doc_type, req.doc_id, vch["id"], btx_id, tenant_id),
        )
        return {"transaction": dict(conn.execute("SELECT * FROM bank_transactions WHERE id = ?", (btx_id,)).fetchone()), "voucher": vch}


# --- GST IMS & Statutory Compliance ---

@app.get("/api/ims")
def list_ims(tenant_id: str = Query(...)):
    with db_tx() as conn:
        _require_tenant(conn, tenant_id)
        rows = conn.execute(
            "SELECT * FROM ims_items WHERE tenant_id = ? ORDER BY pending_periods_held DESC, invoice_date DESC",
            (tenant_id,),
        ).fetchall()
        items = [dict(r) for r in rows]
        itc_accepted = sum(float(i["gst_amount"]) * (1 if i["doc_type"] != "CN" else -1) for i in items if i["ims_action"] == "accepted")
        itc_pending = sum(float(i["gst_amount"]) * (1 if i["doc_type"] != "CN" else -1) for i in items if i["ims_action"] == "pending")
        return {
            "items": items,
            "summary": {
                "itc_accepted": round(itc_accepted, 2),
                "itc_pending": round(itc_pending, 2),
                "gstr3b_note": "Per GSTN advisory (Oct 2025): recompute GSTR-2B after any IMS action change before filing GSTR-3B. Credit notes can only be held pending for 1 tax period; unactioned CNs past the deadline become deemed accepted.",
            },
        }


@app.post("/api/ims/{ims_id}/action")
def update_ims_action(ims_id: str, req: ImsActionRequest, tenant_id: str = Query(...)):
    with db_tx() as conn:
        item = conn.execute(
            "SELECT * FROM ims_items WHERE id = ? AND tenant_id = ?",
            (ims_id, tenant_id),
        ).fetchone()
        if not item:
            raise HTTPException(status_code=404, detail="IMS item not found.")
        if item["doc_type"] == "CN" and req.ims_action == "pending" and item["pending_periods_held"] >= 1:
            raise HTTPException(
                status_code=409,
                detail="Credit notes cannot be held pending for more than 1 tax period under GSTN IMS rules. Choose Accept or Reject.",
            )
        conn.execute(
            "UPDATE ims_items SET ims_action = ?, notes = COALESCE(?, notes), updated_at = ? WHERE id = ? AND tenant_id = ?",
            (req.ims_action, req.notes, utc_now(), ims_id, tenant_id),
        )
        write_audit(
            conn,
            tenant_id=tenant_id,
            entity_type="ims_item",
            entity_id=ims_id,
            action=f"IMS_{req.ims_action.upper()}",
            actor=req.actor,
            actor_role="CA",
            diff={"invoice_number": item["invoice_number"], "previous": item["ims_action"], "new": req.ims_action},
        )
        return dict(conn.execute("SELECT * FROM ims_items WHERE id = ?", (ims_id,)).fetchone())


@app.get("/api/compliance")
def list_compliance(tenant_id: str = Query(...)):
    with db_tx() as conn:
        _require_tenant(conn, tenant_id)
        rows = conn.execute(
            "SELECT * FROM compliance_tasks WHERE tenant_id = ? ORDER BY due_date ASC",
            (tenant_id,),
        ).fetchall()
        return [dict(r) for r in rows]


@app.post("/api/compliance/{task_id}/status")
def update_compliance_status(task_id: str, req: ComplianceStatusRequest, tenant_id: str = Query(...)):
    with db_tx() as conn:
        task = conn.execute(
            "SELECT * FROM compliance_tasks WHERE id = ? AND tenant_id = ?",
            (task_id, tenant_id),
        ).fetchone()
        if not task:
            raise HTTPException(status_code=404, detail="Compliance task not found.")
        conn.execute(
            "UPDATE compliance_tasks SET status = ?, updated_at = ? WHERE id = ? AND tenant_id = ?",
            (req.status, utc_now(), task_id, tenant_id),
        )
        write_audit(
            conn,
            tenant_id=tenant_id,
            entity_type="compliance_task",
            entity_id=task_id,
            action="COMPLIANCE_STATUS_UPDATED",
            actor=req.actor,
            actor_role="CA",
            diff={"title": task["title"], "previous": task["status"], "new": req.status},
        )
        return dict(conn.execute("SELECT * FROM compliance_tasks WHERE id = ?", (task_id,)).fetchone())


# --- Integration & Linking Readiness API ---

def _serialize_integration(catalog_item: Dict[str, Any], row: Optional[Any], request: Request) -> Dict[str, Any]:
    provider_key = catalog_item["provider_key"]
    base_url = str(request.base_url).rstrip("/")
    webhook_url = f"{base_url}/api/webhooks/razorpayx" if provider_key == "razorpayx" else None
    cfg = json.loads(row["config_json"] or "{}") if row else {}
    return {
        "provider_key": provider_key,
        "display_name": catalog_item["display_name"],
        "category": catalog_item["category"],
        "description": catalog_item["description"],
        "account_label": catalog_item["account_label"],
        "secret_label": catalog_item["secret_label"],
        "required_fields": catalog_item["required_fields"],
        "status": row["status"] if row else "disconnected",
        "environment": row["environment"] if row else "sandbox",
        "endpoint_url": (row["endpoint_url"] if row and row["endpoint_url"] else catalog_item["default_endpoint"]),
        "account_identifier": row["account_identifier"] if row else None,
        "has_secret": bool(row and row["secret_sha256"]),
        "secret_hint": row["secret_hint"] if row else None,
        "config": cfg,
        "webhook_url": webhook_url,
        "last_tested_at": row["last_tested_at"] if row else None,
        "updated_at": row["updated_at"] if row else None,
    }


@app.get("/api/integrations")
def list_integrations(request: Request, tenant_id: str = Query(...)):
    """Returns per-tenant external provider readiness with masked secret hints only (never raw secrets)."""
    with db_tx() as conn:
        _require_tenant(conn, tenant_id)
        rows = conn.execute(
            "SELECT * FROM integrations WHERE tenant_id = ?",
            (tenant_id,),
        ).fetchall()
        by_key = {r["provider_key"]: r for r in rows}
        return [_serialize_integration(cat, by_key.get(cat["provider_key"]), request) for cat in INTEGRATION_CATALOG]


@app.post("/api/integrations/{provider_key}")
def update_integration(
    provider_key: str,
    req: IntegrationUpdateRequest,
    request: Request,
    tenant_id: str = Query(...),
):
    """
    Stores per-tenant integration settings. Raw secrets are NEVER stored in plaintext
    or returned in API responses — only secret_hint (last 4 chars) and SHA-256 hash.
    """
    if provider_key not in VALID_PROVIDER_KEYS:
        raise HTTPException(status_code=404, detail=f"Unknown integration provider '{provider_key}'.")
    cat = next(c for c in INTEGRATION_CATALOG if c["provider_key"] == provider_key)
    now = utc_now()

    with db_tx() as conn:
        _require_tenant(conn, tenant_id)
        existing = conn.execute(
            "SELECT * FROM integrations WHERE tenant_id = ? AND provider_key = ?",
            (tenant_id, provider_key),
        ).fetchone()

        env = req.environment or (existing["environment"] if existing else "sandbox")
        endpoint = req.endpoint_url if req.endpoint_url is not None else (existing["endpoint_url"] if existing else cat["default_endpoint"])
        acct_id = req.account_identifier if req.account_identifier is not None else (existing["account_identifier"] if existing else None)
        if req.secret is not None and req.secret.strip():
            s_hint = mask_secret(req.secret)
            s_hash = hash_secret(req.secret)
            secret_updated = True
        else:
            s_hint = existing["secret_hint"] if existing else None
            s_hash = existing["secret_sha256"] if existing else None
            secret_updated = False

        merged_cfg = json.loads(existing["config_json"] or "{}") if existing else {}
        if req.config is not None:
            merged_cfg.update(req.config)

        new_status = req.status
        if new_status is None:
            if acct_id or s_hash:
                new_status = "configured"
            else:
                new_status = "disconnected"

        if existing:
            conn.execute(
                """
                UPDATE integrations
                SET status = ?, environment = ?, endpoint_url = ?, account_identifier = ?,
                    secret_hint = ?, secret_sha256 = ?, config_json = ?, last_tested_at = ?, updated_at = ?
                WHERE tenant_id = ? AND provider_key = ?
                """,
                (new_status, env, endpoint, acct_id, s_hint, s_hash, json.dumps(merged_cfg), now, now, tenant_id, provider_key),
            )
        else:
            conn.execute(
                """
                INSERT INTO integrations (
                    id, tenant_id, provider_key, display_name, status, environment,
                    endpoint_url, account_identifier, secret_hint, secret_sha256, config_json, last_tested_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (new_id("int"), tenant_id, provider_key, cat["display_name"], new_status, env, endpoint, acct_id, s_hint, s_hash, json.dumps(merged_cfg), now, now),
            )

        write_audit(
            conn,
            tenant_id=tenant_id,
            entity_type="integration",
            entity_id=provider_key,
            action="INTEGRATION_UPDATED",
            actor=req.actor,
            actor_role="CA",
            diff={
                "provider_key": provider_key,
                "status": new_status,
                "environment": env,
                "account_identifier": acct_id,
                "secret_updated": secret_updated,
                "secret_hint": s_hint,
            },
        )
        updated = conn.execute(
            "SELECT * FROM integrations WHERE tenant_id = ? AND provider_key = ?",
            (tenant_id, provider_key),
        ).fetchone()
        return _serialize_integration(cat, updated, request)


@app.post("/api/webhooks/razorpayx")
async def razorpayx_webhook(request: Request):
    """
    HMAC-SHA256 verified webhook receiver for RazorpayX payout/settlement events.
    Deduplicates retries atomically using X-Razorpay-Event-Id (or payload SHA-256).
    """
    raw_body = await request.body()
    sig_header = (request.headers.get("X-Razorpay-Signature") or "").strip()
    if not sig_header:
        raise HTTPException(status_code=401, detail="Missing X-Razorpay-Signature header.")

    env_secret = os.environ.get("RAZORPAYX_WEBHOOK_SECRET", "").strip()
    secret = env_secret if env_secret else "arthaops_demo_webhook_secret"
    signature_mode = "env_secret" if env_secret else "demo_env_default"

    expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, sig_header):
        raise HTTPException(status_code=401, detail="Invalid RazorpayX webhook signature.")

    try:
        payload = json.loads(raw_body.decode("utf-8"))
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload.")

    payload_sha256 = hashlib.sha256(raw_body).hexdigest()
    event_id = (request.headers.get("X-Razorpay-Event-Id") or payload.get("event_id") or payload_sha256[:24]).strip()
    event_type = str(payload.get("event") or "unknown")
    tenant_id = payload.get("tenant_id") or (payload.get("payload", {}).get("payout", {}).get("entity", {}).get("notes", {}) or {}).get("tenant_id")

    with db_tx() as conn:
        existing = conn.execute(
            "SELECT id, received_at FROM webhook_events WHERE provider_key = 'razorpayx' AND event_id = ?",
            (event_id,),
        ).fetchone()
        if existing:
            return {
                "status": "duplicate_ignored",
                "event_id": event_id,
                "event_type": event_type,
                "signature_verified": True,
                "signature_mode": signature_mode,
                "first_received_at": existing["received_at"],
            }

        now = utc_now()
        conn.execute(
            """
            INSERT INTO webhook_events (id, provider_key, event_id, event_type, tenant_id, signature_verified, payload_sha256, status, received_at)
            VALUES (?, 'razorpayx', ?, ?, ?, 1, ?, 'processed', ?)
            """,
            (new_id("whe"), event_id, event_type, tenant_id, payload_sha256, now),
        )
        if tenant_id and conn.execute("SELECT 1 FROM tenants WHERE id = ?", (tenant_id,)).fetchone():
            write_audit(
                conn,
                tenant_id=tenant_id,
                entity_type="webhook",
                entity_id=event_id,
                action="RAZORPAYX_WEBHOOK_VERIFIED",
                actor="RazorpayX Webhook",
                actor_role="Integration",
                diff={"event_id": event_id, "event_type": event_type, "signature_mode": signature_mode},
            )

    return {
        "status": "accepted",
        "event_id": event_id,
        "event_type": event_type,
        "signature_verified": True,
        "signature_mode": signature_mode,
        "received_at": now,
    }


# --- MCA Edit Log (Audit Trail) ---

@app.get("/api/audit-log")
def list_audit_log(tenant_id: str = Query(...)):
    with db_tx() as conn:
        _require_tenant(conn, tenant_id)
        rows = conn.execute(
            "SELECT * FROM audit_log WHERE tenant_id = ? ORDER BY created_at DESC LIMIT 120",
            (tenant_id,),
        ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["diff"] = json.loads(d.get("diff_json") or "{}")
            out.append(d)
        return out


# --- CA Export Endpoints ---

@app.get("/api/exports/tally-xml")
def export_tally_xml(tenant_id: str = Query(...)):
    with db_tx() as conn:
        _require_tenant(conn, tenant_id)
        xml_data = generate_tally_xml(conn, tenant_id)
    return Response(
        content=xml_data,
        media_type="application/xml",
        headers={"Content-Disposition": f'attachment; filename="arthaops-tally-{tenant_id}.xml"'},
    )


@app.get("/api/exports/purchase-register-csv")
def export_purchase_register(tenant_id: str = Query(...)):
    with db_tx() as conn:
        _require_tenant(conn, tenant_id)
        csv_data = generate_purchase_register_csv(conn, tenant_id)
    return Response(
        content=csv_data,
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="arthaops-purchase-register-{tenant_id}.csv"'},
    )


@app.get("/api/exports/tds-csv")
def export_tds(tenant_id: str = Query(...)):
    with db_tx() as conn:
        _require_tenant(conn, tenant_id)
        csv_data = generate_tds_csv(conn, tenant_id)
    return Response(
        content=csv_data,
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="arthaops-tds-{tenant_id}.csv"'},
    )


@app.get("/api/exports/audit-log-csv")
def export_audit_log(tenant_id: str = Query(...)):
    with db_tx() as conn:
        _require_tenant(conn, tenant_id)
        csv_data = generate_audit_log_csv(conn, tenant_id)
    return Response(
        content=csv_data,
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="arthaops-mca-edit-log-{tenant_id}.csv"'},
    )


# --- Frontend Serving ---

if FRONTEND_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")


@app.get("/")
def serve_index():
    return FileResponse(str(FRONTEND_DIR / "index.html"))


if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("PORT", 8080))
    host = "0.0.0.0" if os.environ.get("K_SERVICE") else "127.0.0.1"
    uvicorn.run(app, host=host, port=port)

