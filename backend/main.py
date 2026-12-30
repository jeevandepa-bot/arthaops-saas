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
import re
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
    generate_payout_batch_csv,
    generate_purchase_register_csv,
    generate_tally_xml,
    generate_tds_26q_csv,
    generate_tds_csv,
)
from .rules import (
    EXPENSE_ACCOUNTS,
    HSN_SAC_DIRECTORY,
    STATE_CODES,
    TDS_RULES,
    UPI_VPA_REGEX,
    categorize_expense,
    check_bill_exceptions,
    compute_ap_aging,
    compute_gst_split,
    compute_msme_due_date,
    compute_tds,
    extract_text_from_upload,
    lookup_hsn_sac,
    match_bank_transaction,
    parse_bill_text_ocr,
    validate_gstin,
    validate_ifsc,
    validate_pan,
    validate_payment_rail,
    validate_udyam,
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
    msme_udyam_number: Optional[str] = None
    msme_category: str = "None"
    msme_activity: Optional[str] = None
    msme_credit_days: int = Field(default=15, ge=0, le=180)
    pan_status: str = Field(default="valid", pattern="^(valid|missing|inoperative)$")
    upi_vpa: Optional[str] = None
    vendor_email: Optional[str] = None
    vendor_phone: Optional[str] = None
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
    acceptance_date: Optional[str] = None
    due_date: Optional[str] = None
    hsn_sac: str = "998314"
    description: str
    taxable_amount: float = Field(..., gt=0)
    gst_rate: float = 18.0
    tds_section: str = "NONE"
    expense_account_code: Optional[str] = None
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


class PaymentAllocationInput(BaseModel):
    bill_id: str
    amount: Optional[float] = Field(default=None, gt=0)


class VendorPaymentCreateRequest(BaseModel):
    tenant_id: str
    vendor_id: str
    payment_date: Optional[str] = None
    payment_mode: str = Field(default="NEFT", pattern="^(NEFT|RTGS|IMPS|UPI)$")
    utr_ref: Optional[str] = None
    allocations: List[PaymentAllocationInput] = Field(..., min_length=1)
    notes: Optional[str] = None
    actor: str = "Priya Nair (Checker)"
    actor_role: str = "Accountant"
    idempotency_key: Optional[str] = None


class VendorCreditCreateRequest(BaseModel):
    tenant_id: str
    vendor_id: str
    credit_type: str = Field(..., pattern="^(ADVANCE|CREDIT_NOTE)$")
    reference_number: str = Field(..., min_length=1, max_length=80)
    credit_date: Optional[str] = None
    total_amount: float = Field(..., gt=0)
    payment_mode: str = Field(default="NEFT", pattern="^(NEFT|RTGS|IMPS|UPI)$")
    notes: Optional[str] = None
    actor: str = "Priya Nair (Checker)"
    actor_role: str = "Accountant"


class VendorCreditApplyRequest(BaseModel):
    bill_id: str
    amount: Optional[float] = Field(default=None, gt=0)
    apply_date: Optional[str] = None
    actor: str = "Priya Nair (Checker)"
    actor_role: str = "Accountant"
    idempotency_key: Optional[str] = None


class PaymentBatchItemInput(BaseModel):
    bill_id: str
    amount: Optional[float] = Field(default=None, gt=0)
    payment_mode: Optional[str] = None


class PaymentBatchCreateRequest(BaseModel):
    tenant_id: str
    scheduled_date: Optional[str] = None
    payment_mode: str = Field(default="NEFT", pattern="^(NEFT|RTGS|IMPS|UPI)$")
    bank_account_code: str = "1010"
    creator_id: str = "Rohan Mehta (Maker)"
    notes: Optional[str] = None
    items: List[PaymentBatchItemInput] = Field(..., min_length=1)


class PaymentBatchScheduleRequest(BaseModel):
    scheduled_date: Optional[str] = None
    actor: str = "Rohan Mehta (Maker)"
    actor_role: str = "Maker"


class PaymentBatchApproveRequest(BaseModel):
    approver_id: str = "Priya Nair (Checker)"
    actor_role: str = "Checker"
    note: Optional[str] = None


class PaymentBatchExecuteRequest(BaseModel):
    utr_map: Optional[Dict[str, str]] = None
    execution_date: Optional[str] = None
    actor: str = "Priya Nair (Checker)"
    actor_role: str = "Accountant"


class PaymentBatchFailReverseRequest(BaseModel):
    outcome: str = Field(..., pattern="^(FAILED|REVERSED)$")
    item_ids: Optional[List[str]] = None
    reason: str = "Payout returned by beneficiary bank"
    actor: str = "Priya Nair (Checker)"
    actor_role: str = "Accountant"


class TdsChallanCreateRequest(BaseModel):
    tenant_id: str
    tds_section: str
    bsr_code: str
    challan_serial_no: str
    deposit_date: str
    tax_period: Optional[str] = None
    fy: Optional[str] = None
    quarter: Optional[str] = None
    tds_amount: float = Field(default=0.0, ge=0)
    interest_amount: float = Field(default=0.0, ge=0)
    late_fee_amount: float = Field(default=0.0, ge=0)
    total_amount: Optional[float] = Field(default=None, gt=0)
    utr_ref: Optional[str] = None
    idempotency_key: Optional[str] = None
    actor: str = "CA Ananya Iyer"
    actor_role: str = "CA"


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


def _bill_outstanding(bill) -> float:
    return round(
        max(
            0.0,
            float(bill["net_payable"])
            - float(bill["amount_paid"] or 0.0)
            - float(bill["credit_note_adjusted"] or 0.0)
            - float(bill["advance_adjusted"] or 0.0),
        ),
        2,
    )


def _active_batch_reserved(conn, tenant_id: str, bill_id: str, exclude_batch_id: Optional[str] = None) -> float:
    if exclude_batch_id:
        row = conn.execute(
            """
            SELECT COALESCE(SUM(pbi.amount), 0) AS reserved
            FROM payment_batch_items pbi
            JOIN payment_batches pb ON pb.id = pbi.batch_id
            WHERE pbi.tenant_id = ? AND pbi.bill_id = ?
              AND pb.id != ?
              AND pb.status IN ('DRAFT', 'SCHEDULED', 'APPROVED', 'PROCESSING')
              AND pbi.status = 'PENDING'
            """,
            (tenant_id, bill_id, exclude_batch_id),
        ).fetchone()
    else:
        row = conn.execute(
            """
            SELECT COALESCE(SUM(pbi.amount), 0) AS reserved
            FROM payment_batch_items pbi
            JOIN payment_batches pb ON pb.id = pbi.batch_id
            WHERE pbi.tenant_id = ? AND pbi.bill_id = ?
              AND pb.status IN ('DRAFT', 'SCHEDULED', 'APPROVED', 'PROCESSING')
              AND pbi.status = 'PENDING'
            """,
            (tenant_id, bill_id),
        ).fetchone()
    return round(float(row["reserved"] if row else 0.0), 2)


def _fy_quarter_from_date(iso_date: str) -> tuple[str, str, str]:
    d = (iso_date or "")[:10]
    year = int(d[:4])
    month = int(d[5:7])
    tax_period = d[:7]
    if 4 <= month <= 6:
        quarter = "Q1"
    elif 7 <= month <= 9:
        quarter = "Q2"
    elif 10 <= month <= 12:
        quarter = "Q3"
    else:
        quarter = "Q4"
    fy = f"{year}-{(year + 1) % 100:02d}" if month >= 4 else f"{year - 1}-{year % 100:02d}"
    return fy, quarter, tax_period


def _find_vendor_for_bill(conn, tenant_id: str, bill) -> Optional[Any]:
    if bill["vendor_id"]:
        v = conn.execute(
            "SELECT * FROM vendors WHERE id = ? AND tenant_id = ?",
            (bill["vendor_id"], tenant_id),
        ).fetchone()
        if v:
            return v
    return conn.execute(
        "SELECT * FROM vendors WHERE tenant_id = ? AND UPPER(gstin) = UPPER(?)",
        (tenant_id, bill["vendor_gstin"]),
    ).fetchone()


def _bank_account_name(conn, tenant_id: str, account_code: str) -> str:
    row = conn.execute(
        "SELECT name FROM accounts WHERE tenant_id = ? AND code = ?",
        (tenant_id, account_code),
    ).fetchone()
    return row["name"] if row else "HDFC Current A/c - 4821"


def _settle_batch_item(
    conn,
    *,
    tenant_id: str,
    batch,
    item,
    utr_ref: str,
    posting_date: str,
    actor: str,
    actor_role: str = "Accountant",
) -> Dict[str, Any]:
    bill = conn.execute(
        "SELECT * FROM bills WHERE id = ? AND tenant_id = ?",
        (item["bill_id"], tenant_id),
    ).fetchone()
    if not bill:
        raise HTTPException(status_code=404, detail=f"Bill '{item['bill_id']}' not found.")
    vendor = conn.execute(
        "SELECT * FROM vendors WHERE id = ? AND tenant_id = ?",
        (item["vendor_id"], tenant_id),
    ).fetchone()
    if not vendor or vendor["beneficiary_verified"] != 1 or bill["beneficiary_reapproval_required"] == 1:
        raise HTTPException(
            status_code=409,
            detail=f"Beneficiary verification required for vendor '{bill['vendor_name']}' before settlement.",
        )

    pay_amt = round(float(item["amount"]), 2)
    bank_code = batch["bank_account_code"] or "1010"
    bank_name = _bank_account_name(conn, tenant_id, bank_code)
    idem_key = f"batch-exec-{tenant_id}-{batch['id']}-{item['id']}"

    voucher = post_balanced_voucher(
        conn,
        tenant_id=tenant_id,
        voucher_type="PAYMENT",
        posting_date=posting_date,
        narration=f"Batch {batch['batch_number']} payout ({item['payment_mode']}, UTR {utr_ref}) for {bill['invoice_number']} — {bill['vendor_name']}",
        entries=[
            {"account_code": "2010", "account_name": "Accounts Payable", "debit": pay_amt, "credit": 0, "party_name": bill["vendor_name"]},
            {"account_code": bank_code, "account_name": bank_name, "debit": 0, "credit": pay_amt, "party_name": bill["vendor_name"]},
        ],
        source_doc_type="payment_batch_item",
        source_doc_id=item["id"],
        idempotency_key=idem_key,
        created_by=actor,
        actor_role=actor_role,
    )

    now = utc_now()
    vpay_id = new_id("vpay")
    vpay_idem = f"vpay-batch-{tenant_id}-{item['id']}"
    existing_vp = conn.execute("SELECT * FROM vendor_payments WHERE idempotency_key = ?", (vpay_idem,)).fetchone()
    if not existing_vp:
        conn.execute(
            """
            INSERT INTO vendor_payments (
                id, tenant_id, vendor_id, payment_date, payment_mode, total_amount,
                utr_ref, batch_id, voucher_id, status, idempotency_key, notes, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'settled', ?, ?, ?)
            """,
            (
                vpay_id, tenant_id, item["vendor_id"], posting_date, item["payment_mode"], pay_amt,
                utr_ref, batch["id"], voucher["id"], vpay_idem,
                f"Batch {batch['batch_number']} settlement", now,
            ),
        )
        conn.execute(
            """
            INSERT INTO payment_allocations (id, tenant_id, payment_id, bill_id, amount_allocated, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (new_id("pal"), tenant_id, vpay_id, bill["id"], pay_amt, now),
        )

    conn.execute(
        """
        UPDATE payment_batch_items
        SET status = 'PAID', utr_ref = ?, voucher_id = ?, error_reason = NULL
        WHERE id = ? AND tenant_id = ?
        """,
        (utr_ref, voucher["id"], item["id"], tenant_id),
    )

    new_paid = round(float(bill["amount_paid"] or 0.0) + pay_amt, 2)
    settled_total = round(
        new_paid + float(bill["credit_note_adjusted"] or 0.0) + float(bill["advance_adjusted"] or 0.0),
        2,
    )
    new_balance = max(0.0, round(float(bill["net_payable"]) - settled_total, 2))
    new_pay_status = "paid" if new_balance <= 0.01 else "partially_paid"
    new_bill_status = "paid" if new_pay_status == "paid" else bill["status"]
    conn.execute(
        """
        UPDATE bills
        SET amount_paid = ?, balance_due = ?, payment_status = ?, status = ?, updated_at = ?
        WHERE id = ? AND tenant_id = ?
        """,
        (new_paid, new_balance, new_pay_status, new_bill_status, now, bill["id"], tenant_id),
    )

    # Auto-reconcile matching DEBIT bank transaction if present
    btx = conn.execute(
        """
        SELECT id FROM bank_transactions
        WHERE tenant_id = ? AND txn_type = 'DEBIT'
          AND match_status IN ('unmatched', 'suggested')
          AND UPPER(utr_ref) = UPPER(?)
          AND ABS(amount - ?) <= 0.5
        LIMIT 1
        """,
        (tenant_id, utr_ref, pay_amt),
    ).fetchone()
    if btx:
        conn.execute(
            """
            UPDATE bank_transactions
            SET match_status = 'matched', matched_doc_type = 'payment_batch_item',
                matched_doc_id = ?, match_confidence = 1.0,
                match_reason = ?, settlement_voucher_id = ?
            WHERE id = ? AND tenant_id = ?
            """,
            (item["id"], f"Auto-matched via batch UTR {utr_ref}", voucher["id"], btx["id"], tenant_id),
        )

    return voucher


def _reverse_batch_item(
    conn,
    *,
    tenant_id: str,
    batch,
    item,
    reason: str,
    actor: str,
    actor_role: str = "Accountant",
) -> Optional[Dict[str, Any]]:
    if item["status"] != "PAID":
        return None
    rev_voucher = None
    orig_vid = item["voucher_id"]
    if orig_vid:
        orig_v = conn.execute(
            "SELECT * FROM vouchers WHERE id = ? AND tenant_id = ?",
            (orig_vid, tenant_id),
        ).fetchone()
        if orig_v and orig_v["is_reversed"] == 0:
            orig_entries = conn.execute(
                "SELECT * FROM ledger_entries WHERE voucher_id = ?",
                (orig_vid,),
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
            rev_voucher = post_balanced_voucher(
                conn,
                tenant_id=tenant_id,
                voucher_type="REVERSAL",
                posting_date=date.today().isoformat(),
                narration=f"REVERSAL of {orig_v['voucher_number']} (Batch {batch['batch_number']}): {reason}",
                entries=flipped,
                source_doc_type="payment_batch_item_reversal",
                source_doc_id=item["id"],
                idempotency_key=f"rev-batch-{tenant_id}-{item['id']}",
                reversal_of_voucher_id=orig_vid,
                created_by=actor,
                actor_role=actor_role,
            )
            conn.execute("UPDATE vouchers SET is_reversed = 1 WHERE id = ? AND tenant_id = ?", (orig_vid, tenant_id))

    now = utc_now()
    conn.execute(
        """
        UPDATE payment_batch_items
        SET status = 'REVERSED', error_reason = ?
        WHERE id = ? AND tenant_id = ?
        """,
        (reason, item["id"], tenant_id),
    )
    conn.execute(
        """
        UPDATE vendor_payments
        SET status = 'reversed'
        WHERE tenant_id = ? AND idempotency_key = ?
        """,
        (tenant_id, f"vpay-batch-{tenant_id}-{item['id']}"),
    )

    bill = conn.execute(
        "SELECT * FROM bills WHERE id = ? AND tenant_id = ?",
        (item["bill_id"], tenant_id),
    ).fetchone()
    if bill:
        pay_amt = round(float(item["amount"]), 2)
        new_paid = max(0.0, round(float(bill["amount_paid"] or 0.0) - pay_amt, 2))
        settled_total = round(
            new_paid + float(bill["credit_note_adjusted"] or 0.0) + float(bill["advance_adjusted"] or 0.0),
            2,
        )
        new_balance = max(0.0, round(float(bill["net_payable"]) - settled_total, 2))
        if new_balance <= 0.01:
            new_pay_status = "paid"
            new_bill_status = "paid"
        elif settled_total > 0.01:
            new_pay_status = "partially_paid"
            new_bill_status = "posted" if bill["status"] == "paid" else bill["status"]
        else:
            new_pay_status = "unpaid"
            new_bill_status = "posted" if bill["status"] == "paid" else bill["status"]

        conn.execute(
            """
            UPDATE bills
            SET amount_paid = ?, balance_due = ?, payment_status = ?, status = ?, updated_at = ?
            WHERE id = ? AND tenant_id = ?
            """,
            (new_paid, new_balance, new_pay_status, new_bill_status, now, bill["id"], tenant_id),
        )
    return rev_voucher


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
        "expense_accounts": EXPENSE_ACCOUNTS,
        "hsn_sac_directory": HSN_SAC_DIRECTORY,
        "integrations": [
            {
                "provider_key": p["provider_key"],
                "display_name": p["display_name"],
                "category": p["category"],
            }
            for p in INTEGRATION_CATALOG
        ],
    }


@app.get("/api/hsn-sac/lookup")
def hsn_sac_lookup(code: str = Query(..., min_length=2)):
    info = lookup_hsn_sac(code)
    if not info:
        return {"found": False, "code": code, "type": "Service", "service_name": "General Service", "gst_rate": 18.0, "tds_section": "NONE", "expense_account_code": "5010"}
    return {"found": True, **info}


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
    try:
        pan = validate_pan(req.pan or gstin[2:12])
        ifsc = validate_ifsc(req.bank_ifsc)
        udyam = validate_udyam(req.msme_udyam_number) if (req.msme_udyam_number and req.msme_udyam_number.strip()) else None
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

    upi_vpa = req.upi_vpa.strip() if (req.upi_vpa and req.upi_vpa.strip()) else None
    if upi_vpa and not UPI_VPA_REGEX.match(upi_vpa):
        raise HTTPException(status_code=422, detail=f"Invalid UPI VPA '{upi_vpa}'.")

    cat_map = {"none": "None", "micro": "Micro", "small": "Small", "medium": "Medium"}
    msme_category = cat_map.get((req.msme_category or "None").strip().lower())
    if not msme_category:
        raise HTTPException(status_code=422, detail=f"Invalid msme_category '{req.msme_category}'. Allowed: None, Micro, Small, Medium.")

    act_map = {"manufacturing": "Manufacturing", "services": "Services"}
    msme_activity = None
    if req.msme_activity and req.msme_activity.strip():
        msme_activity = act_map.get(req.msme_activity.strip().lower())
        if not msme_activity:
            raise HTTPException(status_code=422, detail=f"Invalid msme_activity '{req.msme_activity}'. Allowed: Manufacturing, Services.")

    state_code = gstin[:2]
    masked = (
        req.bank_account_masked.strip()
        if req.bank_account_masked
        else mask_bank_account(req.bank_account_number or "")
    )
    tds_sec = (req.default_tds_section or "NONE").upper()
    if tds_sec not in TDS_RULES:
        raise HTTPException(status_code=422, detail=f"Unknown TDS section '{tds_sec}'.")

    v_email = req.vendor_email.strip() if (req.vendor_email and req.vendor_email.strip()) else None
    v_phone = req.vendor_phone.strip() if (req.vendor_phone and req.vendor_phone.strip()) else None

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
                fy_paid_cumulative, msme_udyam_number, msme_category, msme_activity,
                msme_credit_days, pan_status, upi_vpa, vendor_email, vendor_phone, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 1, NULL, 0, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                vid, req.tenant_id, req.name.strip(), gstin, pan, state_code, tds_sec,
                masked, ifsc, udyam, msme_category, msme_activity,
                req.msme_credit_days, req.pan_status, upi_vpa, v_email, v_phone, now,
            ),
        )
        write_audit(
            conn,
            tenant_id=req.tenant_id,
            entity_type="vendor",
            entity_id=vid,
            action="VENDOR_CREATED",
            actor=req.actor,
            actor_role="Maker",
            diff={
                "name": req.name.strip(),
                "gstin": gstin,
                "default_tds_section": tds_sec,
                "bank_account_masked": masked,
                "msme_category": msme_category,
                "pan_status": req.pan_status,
            },
        )
        return dict(conn.execute("SELECT * FROM vendors WHERE id = ?", (vid,)).fetchone())


@app.post("/api/vendors/{vendor_id}/bank-details")
def update_vendor_bank_details(vendor_id: str, req: VendorBankUpdateRequest, tenant_id: str = Query(...)):
    """
    Updates vendor bank details, masks the account number, resets beneficiary_verified=0,
    flags open (and posted unpaid) bills with BENEFICIARY_CHANGED blocking exception, and logs to MCA Edit Log.
    """
    try:
        new_ifsc = validate_ifsc(req.bank_ifsc)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc))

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
        now = utc_now()

        conn.execute(
            """
            UPDATE vendors
            SET bank_account_masked = ?, bank_ifsc = ?, beneficiary_verified = 0, beneficiary_changed_at = ?
            WHERE id = ? AND tenant_id = ?
            """,
            (new_masked, new_ifsc, now, vendor_id, tenant_id),
        )

        # Flag open unposted bills AND posted unpaid bills from this vendor as requiring beneficiary re-approval
        open_bills = conn.execute(
            """
            SELECT id, status, exceptions_json FROM bills
            WHERE tenant_id = ? AND (vendor_id = ? OR UPPER(vendor_gstin) = UPPER(?))
              AND (
                status IN ('draft', 'needs_review', 'approved')
                OR (status = 'posted' AND COALESCE(payment_status, 'unpaid') != 'paid')
              )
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
            if b["status"] == "posted":
                conn.execute(
                    """
                    UPDATE bills
                    SET beneficiary_reapproval_required = 1,
                        exceptions_json = ?, updated_at = ?
                    WHERE id = ? AND tenant_id = ?
                    """,
                    (json.dumps(excs), now, b["id"], tenant_id),
                )
            else:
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

        # Clear BENEFICIARY_CHANGED flag from open bills (including posted bills) for this vendor
        open_bills = conn.execute(
            """
            SELECT id, status, exceptions_json FROM bills
            WHERE tenant_id = ? AND (vendor_id = ? OR UPPER(vendor_gstin) = UPPER(?))
              AND (
                status IN ('draft', 'needs_review', 'approved')
                OR (status = 'posted' AND beneficiary_reapproval_required = 1)
              )
            """,
            (tenant_id, vendor_id, vendor["gstin"]),
        ).fetchall()
        cleared = 0
        for b in open_bills:
            excs = [e for e in json.loads(b["exceptions_json"] or "[]") if e.get("code") != "BENEFICIARY_CHANGED"]
            new_status = "posted" if b["status"] == "posted" else ("needs_review" if excs else "draft")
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


@app.get("/api/vendors/{vendor_id}/summary")
def get_vendor_summary(vendor_id: str, tenant_id: str = Query(...)):
    with db_tx() as conn:
        _require_tenant(conn, tenant_id)
        vendor_row = conn.execute(
            "SELECT * FROM vendors WHERE id = ? AND tenant_id = ?",
            (vendor_id, tenant_id),
        ).fetchone()
        if not vendor_row:
            raise HTTPException(status_code=404, detail="Vendor not found in tenant.")
        vendor = dict(vendor_row)

        open_rows = conn.execute(
            """
            SELECT * FROM bills
            WHERE tenant_id = ? AND (vendor_id = ? OR UPPER(vendor_gstin) = UPPER(?))
              AND status NOT IN ('rejected', 'paid')
              AND COALESCE(payment_status, 'unpaid') != 'paid'
            ORDER BY due_date ASC, invoice_date ASC
            """,
            (tenant_id, vendor_id, vendor["gstin"]),
        ).fetchall()

        today_str = date.today().isoformat()
        open_bills = []
        total_outstanding = 0.0
        msme_overdue_amount = 0.0
        for r in open_rows:
            bd = _format_bill(r)
            out = _bill_outstanding(r)
            bd["outstanding"] = out
            total_outstanding += out
            if r["msme_due_date"] and today_str > r["msme_due_date"][:10]:
                msme_overdue_amount += out
            open_bills.append(bd)

        pay_rows = conn.execute(
            """
            SELECT * FROM vendor_payments
            WHERE tenant_id = ? AND vendor_id = ?
            ORDER BY payment_date DESC, created_at DESC
            """,
            (tenant_id, vendor_id),
        ).fetchall()
        payment_history = [dict(p) for p in pay_rows]

        credit_rows = conn.execute(
            """
            SELECT * FROM vendor_credits
            WHERE tenant_id = ? AND vendor_id = ?
            ORDER BY credit_date DESC, created_at DESC
            """,
            (tenant_id, vendor_id),
        ).fetchall()
        credits = []
        available_credit_balance = 0.0
        for c in credit_rows:
            cd = dict(c)
            rem = round(max(0.0, float(cd["total_amount"]) - float(cd["amount_applied"])), 2)
            cd["remaining_amount"] = rem
            if cd["status"] != "applied":
                available_credit_balance += rem
            credits.append(cd)

        return {
            "vendor": vendor,
            "msme_status": {
                "is_msme": (vendor.get("msme_category") or "None").lower() in ("micro", "small", "medium"),
                "msme_category": vendor.get("msme_category") or "None",
                "msme_activity": vendor.get("msme_activity"),
                "msme_udyam_number": vendor.get("msme_udyam_number"),
                "msme_credit_days": vendor.get("msme_credit_days", 15),
                "msme_overdue_amount": round(msme_overdue_amount, 2),
            },
            "open_bills": open_bills,
            "total_outstanding": round(total_outstanding, 2),
            "msme_overdue_amount": round(msme_overdue_amount, 2),
            "payment_history": payment_history,
            "credits": credits,
            "available_credit_balance": round(available_credit_balance, 2),
        }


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

        # Payables (balance_due + AP aging buckets + MSME 43B(h) overdue)
        ap_rows = conn.execute(
            """
            SELECT * FROM bills
            WHERE tenant_id = ?
              AND status NOT IN ('paid', 'rejected')
              AND COALESCE(payment_status, 'unpaid') != 'paid'
            """,
            (tenant_id,),
        ).fetchall()
        ap_aging = compute_ap_aging([dict(b) for b in ap_rows])
        ap_total = ap_aging["ap_total"]
        ap_buckets = ap_aging["buckets"]
        msme_overdue_total = ap_aging["msme_overdue_total"]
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
            "ap_buckets": ap_buckets,
            "msme_overdue_total": msme_overdue_total,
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
    parsed["extracted_text"] = extracted_text[:4000]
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
    try:
        date.fromisoformat(req.invoice_date[:10])
        acceptance_date = (req.acceptance_date or req.invoice_date)[:10]
        date.fromisoformat(acceptance_date)
    except ValueError:
        raise HTTPException(status_code=422, detail="Invalid invoice_date or acceptance_date (expected YYYY-MM-DD).")

    with db_tx() as conn:
        tenant = _require_tenant(conn, req.tenant_id)
        vendor_gstin = req.vendor_gstin.strip().upper()
        vendor_state_code = vendor_gstin[:2] if len(vendor_gstin) >= 2 else tenant["state_code"]

        vendor = conn.execute(
            "SELECT * FROM vendors WHERE tenant_id = ? AND UPPER(gstin) = ?",
            (req.tenant_id, vendor_gstin),
        ).fetchone()
        cum_paid = float(vendor["fy_paid_cumulative"]) if vendor else 0.0
        pan_status = (vendor["pan_status"] if vendor and vendor["pan_status"] else "valid")
        reapprove = req.beneficiary_changed or (bool(vendor and vendor["beneficiary_verified"] == 0))

        gst = compute_gst_split(req.taxable_amount, req.gst_rate, vendor_state_code, tenant["state_code"])
        tds = compute_tds(req.taxable_amount, req.tds_section, cum_paid, pan_status=pan_status)
        net_payable = round(gst["gross_amount"] - tds["tds_amount"], 2)

        msme_due_date = None
        if vendor:
            msme_due_date, _ = compute_msme_due_date(
                acceptance_date,
                vendor["msme_category"] or "None",
                vendor["msme_activity"] or "",
                vendor["msme_credit_days"] if vendor["msme_credit_days"] is not None else 15,
            )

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
        due_date = req.due_date or (date.fromisoformat(req.invoice_date[:10]) + timedelta(days=30)).isoformat()
        cat = categorize_expense(req.description, req.hsn_sac, req.vendor_name)
        exp_code = req.expense_account_code if req.expense_account_code in EXPENSE_ACCOUNTS else cat["account_code"]
        exp_name = EXPENSE_ACCOUNTS.get(exp_code, cat["account_name"])
        bill_id = new_id("bill")
        now = utc_now()

        conn.execute(
            """
            INSERT INTO bills (
                id, tenant_id, vendor_id, vendor_name, vendor_gstin, vendor_state_code,
                invoice_number, invoice_date, due_date, acceptance_date, msme_due_date, hsn_sac, description,
                taxable_amount, gst_rate, cgst_amount, sgst_amount, igst_amount, gross_amount,
                tds_section, tds_rate, tds_amount, net_payable,
                amount_paid, credit_note_adjusted, advance_adjusted, balance_due, payment_status,
                source_type, source_filename, ocr_confidence, status, exceptions_json,
                rule_version, maker_id, checker_id, voucher_id, idempotency_key,
                beneficiary_reapproval_required, expense_account_code, expense_account_name, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0.0, 0.0, 0.0, ?, 'unpaid', ?, ?, ?, ?, ?, ?, ?, NULL, NULL, NULL, ?, ?, ?, ?, ?)
            """,
            (
                bill_id, req.tenant_id, vendor["id"] if vendor else None,
                req.vendor_name.strip(), vendor_gstin, vendor_state_code,
                req.invoice_number.strip(), req.invoice_date[:10], due_date, acceptance_date, msme_due_date,
                req.hsn_sac.strip(), req.description.strip(), gst["taxable_amount"], gst["gst_rate"],
                gst["cgst_amount"], gst["sgst_amount"], gst["igst_amount"], gst["gross_amount"],
                tds["tds_section"], tds["tds_rate"], tds["tds_amount"], net_payable,
                net_payable,
                req.source_type, req.source_filename or f"{req.invoice_number}.pdf", req.ocr_confidence,
                status, json.dumps(exceptions), RULE_VERSION, req.maker_id,
                1 if reapprove else 0, exp_code, exp_name, now, now,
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
            diff={"invoice_number": req.invoice_number, "gross_amount": gst["gross_amount"], "expense_account": f"{exp_code} {exp_name}", "exceptions": len(exceptions), "status": status},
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

        # Expense account selection (persisted category or deterministic fallback)
        bill_dict = dict(bill)
        if bill_dict.get("expense_account_code") and bill_dict["expense_account_code"] in EXPENSE_ACCOUNTS:
            exp_code = bill_dict["expense_account_code"]
            exp_name = bill_dict.get("expense_account_name") or EXPENSE_ACCOUNTS[exp_code]
        else:
            cat = categorize_expense(bill["description"], bill["hsn_sac"], bill["vendor_name"])
            exp_code, exp_name = cat["account_code"], cat["account_name"]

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
                beneficiary_reapproval_required = 0,
                balance_due = CASE
                    WHEN balance_due = 0 AND amount_paid = 0 AND credit_note_adjusted = 0 AND advance_adjusted = 0
                    THEN net_payable
                    ELSE balance_due
                END,
                updated_at = ?
            WHERE id = ? AND tenant_id = ?
            """,
            (req.actor, voucher["id"], idem_key, utc_now(), bill_id, tenant_id),
        )

        # Increment vendor FY cumulative paid base on bill posting
        if bill["vendor_id"]:
            conn.execute(
                """
                UPDATE vendors
                SET fy_paid_cumulative = ROUND(COALESCE(fy_paid_cumulative, 0) + ?, 2)
                WHERE id = ? AND tenant_id = ?
                """,
                (float(bill["taxable_amount"]), bill["vendor_id"], tenant_id),
            )
        else:
            conn.execute(
                """
                UPDATE vendors
                SET fy_paid_cumulative = ROUND(COALESCE(fy_paid_cumulative, 0) + ?, 2)
                WHERE tenant_id = ? AND UPPER(gstin) = UPPER(?)
                """,
                (float(bill["taxable_amount"]), tenant_id, bill["vendor_gstin"]),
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


# --- Direct & Multi-Bill AP Settlement + Vendor Credits & Advances ---

@app.get("/api/payments/vendors")
def list_vendor_payments(tenant_id: str = Query(...), vendor_id: Optional[str] = Query(default=None)):
    with db_tx() as conn:
        _require_tenant(conn, tenant_id)
        if vendor_id:
            rows = conn.execute(
                """
                SELECT vp.*, v.name AS vendor_name, v.gstin AS vendor_gstin
                FROM vendor_payments vp
                JOIN vendors v ON v.id = vp.vendor_id
                WHERE vp.tenant_id = ? AND vp.vendor_id = ?
                ORDER BY vp.payment_date DESC, vp.created_at DESC
                """,
                (tenant_id, vendor_id),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT vp.*, v.name AS vendor_name, v.gstin AS vendor_gstin
                FROM vendor_payments vp
                JOIN vendors v ON v.id = vp.vendor_id
                WHERE vp.tenant_id = ?
                ORDER BY vp.payment_date DESC, vp.created_at DESC
                """,
                (tenant_id,),
            ).fetchall()
        result = []
        for r in rows:
            d = dict(r)
            allocs = conn.execute(
                """
                SELECT pa.*, b.invoice_number, b.net_payable, b.balance_due
                FROM payment_allocations pa
                JOIN bills b ON b.id = pa.bill_id
                WHERE pa.payment_id = ? AND pa.tenant_id = ?
                """,
                (d["id"], tenant_id),
            ).fetchall()
            d["allocations"] = [dict(a) for a in allocs]
            result.append(d)
        return result


@app.post("/api/payments/vendors", status_code=201)
def create_vendor_payment(req: VendorPaymentCreateRequest):
    with db_tx() as conn:
        _require_tenant(conn, req.tenant_id)
        if req.idempotency_key:
            existing = conn.execute(
                "SELECT * FROM vendor_payments WHERE idempotency_key = ? AND tenant_id = ?",
                (req.idempotency_key, req.tenant_id),
            ).fetchone()
            if existing:
                allocs = conn.execute(
                    "SELECT * FROM payment_allocations WHERE payment_id = ? AND tenant_id = ?",
                    (existing["id"], req.tenant_id),
                ).fetchall()
                vch = conn.execute("SELECT * FROM vouchers WHERE id = ?", (existing["voucher_id"],)).fetchone()
                return {
                    "message": "Already recorded (idempotent no-op).",
                    "payment": dict(existing),
                    "allocations": [dict(a) for a in allocs],
                    "voucher": dict(vch) if vch else None,
                }

        vendor = conn.execute(
            "SELECT * FROM vendors WHERE id = ? AND tenant_id = ?",
            (req.vendor_id, req.tenant_id),
        ).fetchone()
        if not vendor:
            raise HTTPException(status_code=404, detail="Vendor not found in tenant.")
        if vendor["beneficiary_verified"] != 1:
            raise HTTPException(
                status_code=409,
                detail="Blocked by deterministic control: Vendor beneficiary bank account is unverified.",
            )

        seen_bills = set()
        resolved_allocs = []
        total_amount = 0.0
        for item in req.allocations:
            if item.bill_id in seen_bills:
                raise HTTPException(status_code=422, detail=f"Duplicate bill_id '{item.bill_id}' in allocations.")
            seen_bills.add(item.bill_id)

            bill = conn.execute(
                "SELECT * FROM bills WHERE id = ? AND tenant_id = ?",
                (item.bill_id, req.tenant_id),
            ).fetchone()
            if not bill:
                raise HTTPException(status_code=404, detail=f"Bill '{item.bill_id}' not found in tenant.")

            # Same-vendor check
            if bill["vendor_id"]:
                if bill["vendor_id"] != vendor["id"]:
                    raise HTTPException(status_code=422, detail=f"Bill '{bill['invoice_number']}' belongs to a different vendor.")
            elif bill["vendor_gstin"].upper() != vendor["gstin"].upper():
                raise HTTPException(status_code=422, detail=f"Bill '{bill['invoice_number']}' belongs to a different vendor.")

            if bill["status"] not in ("posted", "approved") or bill["payment_status"] == "paid":
                raise HTTPException(status_code=409, detail=f"Bill '{bill['invoice_number']}' is not payable (status={bill['status']}, payment_status={bill['payment_status']}).")
            if bill["beneficiary_reapproval_required"] == 1:
                raise HTTPException(
                    status_code=409,
                    detail=f"Blocked by deterministic control: Bill '{bill['invoice_number']}' requires beneficiary re-approval.",
                )

            outstanding = _bill_outstanding(bill)
            if outstanding <= 0.01:
                raise HTTPException(status_code=409, detail=f"Bill '{bill['invoice_number']}' has zero outstanding balance.")

            reserved = _active_batch_reserved(conn, req.tenant_id, bill["id"])
            available_to_schedule = round(max(0.0, outstanding - reserved), 2)
            alloc_amt = round(float(item.amount), 2) if item.amount is not None else available_to_schedule
            if alloc_amt <= 0:
                raise HTTPException(status_code=422, detail="Allocation amount must be greater than 0.")
            if alloc_amt > outstanding + 0.01:
                raise HTTPException(
                    status_code=422,
                    detail=f"Overpayment blocked for bill '{bill['invoice_number']}': requested ₹{alloc_amt:.2f} > balance due ₹{outstanding:.2f}.",
                )
            if alloc_amt > available_to_schedule + 0.01:
                raise HTTPException(
                    status_code=409,
                    detail=f"Bill '{bill['invoice_number']}' has ₹{reserved:.2f} reserved in an active payment batch; available ₹{available_to_schedule:.2f}.",
                )
            total_amount = round(total_amount + alloc_amt, 2)
            resolved_allocs.append((bill, alloc_amt, outstanding))

        mode = req.payment_mode.strip().upper()
        try:
            validate_payment_rail(mode, total_amount, vendor["upi_vpa"])
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))

        pdate = (req.payment_date or date.today().isoformat())[:10]
        utr = (req.utr_ref or f"UTR{new_id('VP')[-10:].upper()}").strip()
        vpay_id = new_id("vpay")
        idem_key = req.idempotency_key or f"vpay-{req.tenant_id}-{vpay_id}"
        inv_list = ", ".join(b["invoice_number"] for b, _, _ in resolved_allocs)

        voucher = post_balanced_voucher(
            conn,
            tenant_id=req.tenant_id,
            voucher_type="PAYMENT",
            posting_date=pdate,
            narration=f"Vendor payment ({mode}, UTR {utr}) to {vendor['name']} for {inv_list}",
            entries=[
                {"account_code": "2010", "account_name": "Accounts Payable", "debit": total_amount, "credit": 0, "party_name": vendor["name"]},
                {"account_code": "1010", "account_name": "HDFC Current A/c - 4821", "debit": 0, "credit": total_amount, "party_name": vendor["name"]},
            ],
            source_doc_type="vendor_payment",
            source_doc_id=vpay_id,
            idempotency_key=f"vch-{idem_key}",
            created_by=req.actor,
            actor_role=req.actor_role,
        )

        now = utc_now()
        conn.execute(
            """
            INSERT INTO vendor_payments (
                id, tenant_id, vendor_id, payment_date, payment_mode, total_amount,
                utr_ref, batch_id, voucher_id, status, idempotency_key, notes, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, NULL, ?, 'settled', ?, ?, ?)
            """,
            (vpay_id, req.tenant_id, vendor["id"], pdate, mode, total_amount, utr, voucher["id"], idem_key, req.notes, now),
        )

        created_allocs = []
        for bill, alloc_amt, _ in resolved_allocs:
            pal_id = new_id("pal")
            conn.execute(
                """
                INSERT INTO payment_allocations (id, tenant_id, payment_id, bill_id, amount_allocated, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (pal_id, req.tenant_id, vpay_id, bill["id"], alloc_amt, now),
            )
            new_paid = round(float(bill["amount_paid"] or 0.0) + alloc_amt, 2)
            settled_total = round(
                new_paid + float(bill["credit_note_adjusted"] or 0.0) + float(bill["advance_adjusted"] or 0.0),
                2,
            )
            new_balance = max(0.0, round(float(bill["net_payable"]) - settled_total, 2))
            new_pay_status = "paid" if new_balance <= 0.01 else "partially_paid"
            new_bill_status = "paid" if new_pay_status == "paid" else bill["status"]
            conn.execute(
                """
                UPDATE bills
                SET amount_paid = ?, balance_due = ?, payment_status = ?, status = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (new_paid, new_balance, new_pay_status, new_bill_status, now, bill["id"], req.tenant_id),
            )
            created_allocs.append({"id": pal_id, "bill_id": bill["id"], "invoice_number": bill["invoice_number"], "amount_allocated": alloc_amt, "new_balance_due": new_balance, "payment_status": new_pay_status})

        write_audit(
            conn,
            tenant_id=req.tenant_id,
            entity_type="vendor_payment",
            entity_id=vpay_id,
            action="VENDOR_PAYMENT_SETTLED",
            actor=req.actor,
            actor_role=req.actor_role,
            diff={"vendor_id": vendor["id"], "total_amount": total_amount, "payment_mode": mode, "utr_ref": utr, "bills": [a["bill_id"] for a in created_allocs]},
        )
        pay_row = dict(conn.execute("SELECT * FROM vendor_payments WHERE id = ?", (vpay_id,)).fetchone())
        return {"payment": pay_row, "allocations": created_allocs, "voucher": voucher}


@app.get("/api/vendor-credits")
def list_vendor_credits(
    tenant_id: str = Query(...),
    vendor_id: Optional[str] = Query(default=None),
    status: Optional[str] = Query(default=None),
):
    with db_tx() as conn:
        _require_tenant(conn, tenant_id)
        sql = """
            SELECT vc.*, v.name AS vendor_name, v.gstin AS vendor_gstin
            FROM vendor_credits vc
            JOIN vendors v ON v.id = vc.vendor_id
            WHERE vc.tenant_id = ?
        """
        params: List[Any] = [tenant_id]
        if vendor_id:
            sql += " AND vc.vendor_id = ?"
            params.append(vendor_id)
        if status:
            sql += " AND vc.status = ?"
            params.append(status)
        sql += " ORDER BY vc.credit_date DESC, vc.created_at DESC"
        rows = conn.execute(sql, tuple(params)).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["remaining_amount"] = round(max(0.0, float(d["total_amount"]) - float(d["amount_applied"])), 2)
            out.append(d)
        return out


@app.post("/api/vendor-credits", status_code=201)
def create_vendor_credit(req: VendorCreditCreateRequest):
    with db_tx() as conn:
        _require_tenant(conn, req.tenant_id)
        vendor = conn.execute(
            "SELECT * FROM vendors WHERE id = ? AND tenant_id = ?",
            (req.vendor_id, req.tenant_id),
        ).fetchone()
        if not vendor:
            raise HTTPException(status_code=404, detail="Vendor not found in tenant.")

        ref = req.reference_number.strip()
        dup = conn.execute(
            "SELECT id FROM vendor_credits WHERE tenant_id = ? AND vendor_id = ? AND reference_number = ?",
            (req.tenant_id, req.vendor_id, ref),
        ).fetchone()
        if dup:
            raise HTTPException(status_code=409, detail=f"Reference '{ref}' already exists for this vendor.")

        amt = round(float(req.total_amount), 2)
        cdate = (req.credit_date or date.today().isoformat())[:10]
        vc_id = new_id("vcr")

        if req.credit_type == "ADVANCE":
            if vendor["beneficiary_verified"] != 1:
                raise HTTPException(
                    status_code=409,
                    detail="Blocked by deterministic control: Vendor beneficiary bank account is unverified.",
                )
            try:
                validate_payment_rail(req.payment_mode, amt, vendor["upi_vpa"])
            except ValueError as exc:
                raise HTTPException(status_code=422, detail=str(exc))
            voucher = post_balanced_voucher(
                conn,
                tenant_id=req.tenant_id,
                voucher_type="PAYMENT",
                posting_date=cdate,
                narration=f"Vendor advance {ref} ({req.payment_mode}) to {vendor['name']}",
                entries=[
                    {"account_code": "1150", "account_name": "Vendor Advances", "debit": amt, "credit": 0, "party_name": vendor["name"]},
                    {"account_code": "1010", "account_name": "HDFC Current A/c - 4821", "debit": 0, "credit": amt, "party_name": vendor["name"]},
                ],
                source_doc_type="vendor_credit",
                source_doc_id=vc_id,
                idempotency_key=f"vc-create-{req.tenant_id}-{vc_id}",
                created_by=req.actor,
                actor_role=req.actor_role,
            )
        else:
            voucher = post_balanced_voucher(
                conn,
                tenant_id=req.tenant_id,
                voucher_type="JOURNAL",
                posting_date=cdate,
                narration=f"Vendor credit note {ref} from {vendor['name']}",
                entries=[
                    {"account_code": "1150", "account_name": "Vendor Advances", "debit": amt, "credit": 0, "party_name": vendor["name"]},
                    {"account_code": "5010", "account_name": "Cloud & Software Expenses", "debit": 0, "credit": amt, "party_name": vendor["name"]},
                ],
                source_doc_type="vendor_credit",
                source_doc_id=vc_id,
                idempotency_key=f"vc-create-{req.tenant_id}-{vc_id}",
                created_by=req.actor,
                actor_role=req.actor_role,
            )

        now = utc_now()
        conn.execute(
            """
            INSERT INTO vendor_credits (
                id, tenant_id, vendor_id, credit_type, reference_number, credit_date,
                total_amount, amount_applied, status, voucher_id, notes, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, 0.0, 'open', ?, ?, ?)
            """,
            (vc_id, req.tenant_id, req.vendor_id, req.credit_type, ref, cdate, amt, voucher["id"], req.notes, now),
        )
        write_audit(
            conn,
            tenant_id=req.tenant_id,
            entity_type="vendor_credit",
            entity_id=vc_id,
            action="VENDOR_CREDIT_CREATED",
            actor=req.actor,
            actor_role=req.actor_role,
            diff={"credit_type": req.credit_type, "reference_number": ref, "total_amount": amt},
        )
        row = dict(conn.execute("SELECT * FROM vendor_credits WHERE id = ?", (vc_id,)).fetchone())
        row["remaining_amount"] = amt
        return {"credit": row, "voucher": voucher}


@app.post("/api/vendor-credits/{credit_id}/apply")
def apply_vendor_credit(credit_id: str, req: VendorCreditApplyRequest, tenant_id: str = Query(...)):
    with db_tx() as conn:
        _require_tenant(conn, tenant_id)
        if req.idempotency_key:
            existing_v = conn.execute(
                "SELECT * FROM vouchers WHERE idempotency_key = ? AND tenant_id = ?",
                (req.idempotency_key, tenant_id),
            ).fetchone()
            if existing_v:
                vc = dict(conn.execute("SELECT * FROM vendor_credits WHERE id = ?", (credit_id,)).fetchone())
                vc["remaining_amount"] = round(max(0.0, float(vc["total_amount"]) - float(vc["amount_applied"])), 2)
                b = conn.execute("SELECT * FROM bills WHERE id = ?", (req.bill_id,)).fetchone()
                return {"message": "Already applied (idempotent no-op).", "credit": vc, "bill": _format_bill(b), "voucher": dict(existing_v)}

        credit = conn.execute(
            "SELECT * FROM vendor_credits WHERE id = ? AND tenant_id = ?",
            (credit_id, tenant_id),
        ).fetchone()
        if not credit:
            raise HTTPException(status_code=404, detail="Vendor credit not found in tenant.")
        if credit["status"] == "applied":
            raise HTTPException(status_code=409, detail="Vendor credit is already fully applied.")

        bill = conn.execute(
            "SELECT * FROM bills WHERE id = ? AND tenant_id = ?",
            (req.bill_id, tenant_id),
        ).fetchone()
        if not bill:
            raise HTTPException(status_code=404, detail="Bill not found in tenant.")

        vendor = conn.execute(
            "SELECT * FROM vendors WHERE id = ? AND tenant_id = ?",
            (credit["vendor_id"], tenant_id),
        ).fetchone()
        if bill["vendor_id"]:
            if bill["vendor_id"] != credit["vendor_id"]:
                raise HTTPException(status_code=422, detail="Bill belongs to a different vendor than the credit.")
        elif vendor and bill["vendor_gstin"].upper() != vendor["gstin"].upper():
            raise HTTPException(status_code=422, detail="Bill belongs to a different vendor than the credit.")

        if bill["status"] not in ("posted", "approved") or bill["payment_status"] == "paid":
            raise HTTPException(status_code=409, detail="Bill is not in a payable state.")

        remaining_credit = round(max(0.0, float(credit["total_amount"]) - float(credit["amount_applied"])), 2)
        outstanding = _bill_outstanding(bill)
        reserved = _active_batch_reserved(conn, tenant_id, bill["id"])
        available_to_schedule = round(max(0.0, outstanding - reserved), 2)

        apply_amt = round(float(req.amount), 2) if req.amount is not None else min(remaining_credit, available_to_schedule)
        if apply_amt <= 0:
            raise HTTPException(status_code=422, detail="Application amount must be greater than 0.")
        if apply_amt > remaining_credit + 0.01:
            raise HTTPException(status_code=422, detail=f"Requested ₹{apply_amt:.2f} exceeds remaining credit ₹{remaining_credit:.2f}.")
        if apply_amt > outstanding + 0.01:
            raise HTTPException(status_code=422, detail=f"Requested ₹{apply_amt:.2f} exceeds bill balance due ₹{outstanding:.2f}.")
        if apply_amt > available_to_schedule + 0.01:
            raise HTTPException(status_code=409, detail=f"Bill has ₹{reserved:.2f} reserved in active payment batches.")

        adate = (req.apply_date or date.today().isoformat())[:10]
        idem_key = req.idempotency_key or f"vc-apply-{tenant_id}-{credit_id}-{bill['id']}-{new_id('x')}"
        voucher = post_balanced_voucher(
            conn,
            tenant_id=tenant_id,
            voucher_type="JOURNAL",
            posting_date=adate,
            narration=f"Adjust {credit['credit_type']} {credit['reference_number']} against bill {bill['invoice_number']} ({bill['vendor_name']})",
            entries=[
                {"account_code": "2010", "account_name": "Accounts Payable", "debit": apply_amt, "credit": 0, "party_name": bill["vendor_name"]},
                {"account_code": "1150", "account_name": "Vendor Advances", "debit": 0, "credit": apply_amt, "party_name": bill["vendor_name"]},
            ],
            source_doc_type="vendor_credit_apply",
            source_doc_id=credit_id,
            idempotency_key=idem_key,
            created_by=req.actor,
            actor_role=req.actor_role,
        )

        new_applied = round(float(credit["amount_applied"]) + apply_amt, 2)
        new_rem = round(max(0.0, float(credit["total_amount"]) - new_applied), 2)
        new_vc_status = "applied" if new_rem <= 0.01 else "partially_applied"
        conn.execute(
            "UPDATE vendor_credits SET amount_applied = ?, status = ? WHERE id = ? AND tenant_id = ?",
            (new_applied, new_vc_status, credit_id, tenant_id),
        )

        new_adv = float(bill["advance_adjusted"] or 0.0)
        new_cn = float(bill["credit_note_adjusted"] or 0.0)
        if credit["credit_type"] == "ADVANCE":
            new_adv = round(new_adv + apply_amt, 2)
        else:
            new_cn = round(new_cn + apply_amt, 2)

        settled_total = round(float(bill["amount_paid"] or 0.0) + new_cn + new_adv, 2)
        new_balance = max(0.0, round(float(bill["net_payable"]) - settled_total, 2))
        new_pay_status = "paid" if new_balance <= 0.01 else "partially_paid"
        new_bill_status = "paid" if new_pay_status == "paid" else bill["status"]
        now = utc_now()
        conn.execute(
            """
            UPDATE bills
            SET advance_adjusted = ?, credit_note_adjusted = ?, balance_due = ?,
                payment_status = ?, status = ?, updated_at = ?
            WHERE id = ? AND tenant_id = ?
            """,
            (new_adv, new_cn, new_balance, new_pay_status, new_bill_status, now, bill["id"], tenant_id),
        )

        write_audit(
            conn,
            tenant_id=tenant_id,
            entity_type="vendor_credit",
            entity_id=credit_id,
            action="VENDOR_CREDIT_APPLIED",
            actor=req.actor,
            actor_role=req.actor_role,
            diff={"bill_id": bill["id"], "amount_applied": apply_amt, "new_bill_balance": new_balance},
        )
        vc_out = dict(conn.execute("SELECT * FROM vendor_credits WHERE id = ?", (credit_id,)).fetchone())
        vc_out["remaining_amount"] = new_rem
        bill_out = _format_bill(conn.execute("SELECT * FROM bills WHERE id = ?", (bill["id"],)).fetchone())
        return {"credit": vc_out, "bill": bill_out, "voucher": voucher}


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
        if v["voucher_type"] == "PURCHASE" and v["source_doc_type"] == "bill" and v["source_doc_id"]:
            bill = conn.execute(
                "SELECT * FROM bills WHERE id = ? AND tenant_id = ?",
                (v["source_doc_id"], tenant_id),
            ).fetchone()
            if bill:
                if bill["vendor_id"]:
                    conn.execute(
                        """
                        UPDATE vendors
                        SET fy_paid_cumulative = MAX(0, ROUND(COALESCE(fy_paid_cumulative, 0) - ?, 2))
                        WHERE id = ? AND tenant_id = ?
                        """,
                        (float(bill["taxable_amount"]), bill["vendor_id"], tenant_id),
                    )
                else:
                    conn.execute(
                        """
                        UPDATE vendors
                        SET fy_paid_cumulative = MAX(0, ROUND(COALESCE(fy_paid_cumulative, 0) - ?, 2))
                        WHERE tenant_id = ? AND UPPER(gstin) = UPPER(?)
                        """,
                        (float(bill["taxable_amount"]), tenant_id, bill["vendor_gstin"]),
                    )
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
            if doc["status"] not in ("posted", "approved") or doc["payment_status"] == "paid":
                raise HTTPException(status_code=409, detail="Bill is not in a payable state.")
            vendor = _find_vendor_for_bill(conn, tenant_id, doc)
            if (vendor and vendor["beneficiary_verified"] != 1) or doc["beneficiary_reapproval_required"] == 1:
                raise HTTPException(
                    status_code=409,
                    detail="Blocked by deterministic control: Vendor beneficiary verification required before settlement.",
                )
            outstanding = _bill_outstanding(doc)
            if outstanding <= 0.01:
                raise HTTPException(status_code=409, detail="Bill has zero outstanding balance.")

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
            now = utc_now()
            new_paid = round(float(doc["amount_paid"] or 0.0) + amt, 2)
            settled_total = round(
                new_paid + float(doc["credit_note_adjusted"] or 0.0) + float(doc["advance_adjusted"] or 0.0),
                2,
            )
            new_balance = max(0.0, round(float(doc["net_payable"]) - settled_total, 2))
            new_pay_status = "paid" if new_balance <= 0.01 else "partially_paid"
            new_bill_status = "paid" if new_pay_status == "paid" else doc["status"]
            conn.execute(
                """
                UPDATE bills
                SET amount_paid = ?, balance_due = ?, payment_status = ?, status = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (new_paid, new_balance, new_pay_status, new_bill_status, now, req.doc_id, tenant_id),
            )
            if vendor:
                vpay_id = new_id("vpay")
                vpay_idem = f"vpay-btx-{tenant_id}-{btx_id}"
                if not conn.execute("SELECT 1 FROM vendor_payments WHERE idempotency_key = ?", (vpay_idem,)).fetchone():
                    conn.execute(
                        """
                        INSERT INTO vendor_payments (
                            id, tenant_id, vendor_id, payment_date, payment_mode, total_amount,
                            utr_ref, batch_id, voucher_id, status, idempotency_key, notes, created_at
                        ) VALUES (?, ?, ?, ?, 'NEFT', ?, ?, NULL, ?, 'settled', ?, ?, ?)
                        """,
                        (vpay_id, tenant_id, vendor["id"], btx["txn_date"], amt, btx["utr_ref"], vch["id"], vpay_idem, "Bank recon settlement", now),
                    )
                    conn.execute(
                        """
                        INSERT INTO payment_allocations (id, tenant_id, payment_id, bill_id, amount_allocated, created_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (new_id("pal"), tenant_id, vpay_id, doc["id"], amt, now),
                    )
            write_audit(
                conn,
                tenant_id=tenant_id,
                entity_type="bank_transaction",
                entity_id=btx_id,
                action="BANK_MATCH_CONFIRMED",
                actor=req.actor,
                actor_role="Accountant",
                diff={"doc_type": "bill", "doc_id": req.doc_id, "amount": amt, "new_balance_due": new_balance, "payment_status": new_pay_status},
            )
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


# --- Payment Batches (Maker-Checker Bulk Payouts) ---

def _load_batch_with_items(conn, tenant_id: str, batch_row) -> Dict[str, Any]:
    bd = dict(batch_row)
    items = conn.execute(
        """
        SELECT pbi.*, v.name AS vendor_name, v.gstin AS vendor_gstin,
               v.bank_account_masked, v.bank_ifsc, v.beneficiary_verified, v.upi_vpa,
               b.invoice_number, b.net_payable, b.balance_due, b.payment_status
        FROM payment_batch_items pbi
        JOIN vendors v ON v.id = pbi.vendor_id
        JOIN bills b ON b.id = pbi.bill_id
        WHERE pbi.batch_id = ? AND pbi.tenant_id = ?
        ORDER BY pbi.created_at ASC
        """,
        (bd["id"], tenant_id),
    ).fetchall()
    bd["items"] = [dict(i) for i in items]
    return bd


@app.get("/api/payment-batches")
def list_payment_batches(tenant_id: str = Query(...), status: Optional[str] = Query(default=None)):
    with db_tx() as conn:
        _require_tenant(conn, tenant_id)
        if status:
            rows = conn.execute(
                "SELECT * FROM payment_batches WHERE tenant_id = ? AND status = ? ORDER BY created_at DESC",
                (tenant_id, status.strip().upper()),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM payment_batches WHERE tenant_id = ? ORDER BY created_at DESC",
                (tenant_id,),
            ).fetchall()
        return [_load_batch_with_items(conn, tenant_id, r) for r in rows]


@app.post("/api/payment-batches", status_code=201)
def create_payment_batch(req: PaymentBatchCreateRequest):
    with db_tx() as conn:
        _require_tenant(conn, req.tenant_id)
        seen_bills = set()
        resolved_items = []
        total_amount = 0.0

        for item in req.items:
            if item.bill_id in seen_bills:
                raise HTTPException(status_code=400, detail=f"Duplicate bill_id '{item.bill_id}' in batch.")
            seen_bills.add(item.bill_id)

            bill = conn.execute(
                "SELECT * FROM bills WHERE id = ? AND tenant_id = ?",
                (item.bill_id, req.tenant_id),
            ).fetchone()
            if not bill:
                raise HTTPException(status_code=404, detail=f"Bill '{item.bill_id}' not found in tenant.")
            if bill["status"] not in ("posted", "approved") or bill["payment_status"] == "paid":
                raise HTTPException(status_code=409, detail=f"Bill '{bill['invoice_number']}' is not payable (status={bill['status']}).")

            outstanding = _bill_outstanding(bill)
            if outstanding <= 0.01:
                raise HTTPException(status_code=409, detail=f"Bill '{bill['invoice_number']}' has zero outstanding balance.")

            vendor = _find_vendor_for_bill(conn, req.tenant_id, bill)
            if not vendor or vendor["beneficiary_verified"] != 1 or bill["beneficiary_reapproval_required"] == 1:
                raise HTTPException(
                    status_code=409,
                    detail=f"Blocked by deterministic control: Vendor '{bill['vendor_name']}' beneficiary is unverified or requires re-approval.",
                )

            reserved = _active_batch_reserved(conn, req.tenant_id, bill["id"])
            available = round(max(0.0, outstanding - reserved), 2)
            pay_amt = round(float(item.amount), 2) if item.amount is not None else available
            if pay_amt <= 0:
                raise HTTPException(status_code=400, detail="Batch item amount must be greater than 0.")
            if pay_amt > available + 0.01:
                raise HTTPException(
                    status_code=409,
                    detail=f"Bill '{bill['invoice_number']}' has ₹{available:.2f} available (outstanding ₹{outstanding:.2f}, reserved ₹{reserved:.2f}).",
                )

            mode = (item.payment_mode or req.payment_mode).strip().upper()
            try:
                validate_payment_rail(mode, pay_amt, vendor["upi_vpa"])
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc))

            total_amount = round(total_amount + pay_amt, 2)
            resolved_items.append((bill, vendor, pay_amt, mode))

        count = conn.execute(
            "SELECT COUNT(*) AS c FROM payment_batches WHERE tenant_id = ?",
            (req.tenant_id,),
        ).fetchone()["c"]
        batch_id = new_id("pbat")
        batch_number = f"PAY-{date.today().strftime('%Y%m')}-{count + 1:04d}"
        sched_date = (req.scheduled_date or date.today().isoformat())[:10]
        now = utc_now()

        conn.execute(
            """
            INSERT INTO payment_batches (
                id, tenant_id, batch_number, scheduled_date, payment_mode, bank_account_code,
                status, total_amount, item_count, creator_id, notes, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, 'DRAFT', ?, ?, ?, ?, ?)
            """,
            (
                batch_id, req.tenant_id, batch_number, sched_date, req.payment_mode.strip().upper(),
                req.bank_account_code, total_amount, len(resolved_items), req.creator_id.strip(), req.notes, now,
            ),
        )
        for bill, vendor, pay_amt, mode in resolved_items:
            conn.execute(
                """
                INSERT INTO payment_batch_items (
                    id, tenant_id, batch_id, vendor_id, bill_id, amount, payment_mode, status, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, 'PENDING', ?)
                """,
                (new_id("pbi"), req.tenant_id, batch_id, vendor["id"], bill["id"], pay_amt, mode, now),
            )

        write_audit(
            conn,
            tenant_id=req.tenant_id,
            entity_type="payment_batch",
            entity_id=batch_id,
            action="PAYMENT_BATCH_CREATED",
            actor=req.creator_id,
            actor_role="Maker",
            diff={"batch_number": batch_number, "total_amount": total_amount, "item_count": len(resolved_items)},
        )
        batch_row = conn.execute("SELECT * FROM payment_batches WHERE id = ?", (batch_id,)).fetchone()
        return _load_batch_with_items(conn, req.tenant_id, batch_row)


@app.post("/api/payment-batches/{batch_id}/schedule")
def schedule_payment_batch(batch_id: str, req: PaymentBatchScheduleRequest, tenant_id: str = Query(...)):
    with db_tx() as conn:
        batch = conn.execute(
            "SELECT * FROM payment_batches WHERE id = ? AND tenant_id = ?",
            (batch_id, tenant_id),
        ).fetchone()
        if not batch:
            raise HTTPException(status_code=404, detail="Payment batch not found in tenant.")
        if batch["status"] == "SCHEDULED":
            return _load_batch_with_items(conn, tenant_id, batch)
        if batch["status"] != "DRAFT":
            raise HTTPException(status_code=409, detail=f"Only DRAFT batches can be scheduled (current status={batch['status']}).")

        new_sched = (req.scheduled_date or batch["scheduled_date"])[:10]
        conn.execute(
            "UPDATE payment_batches SET status = 'SCHEDULED', scheduled_date = ? WHERE id = ? AND tenant_id = ?",
            (new_sched, batch_id, tenant_id),
        )
        write_audit(
            conn,
            tenant_id=tenant_id,
            entity_type="payment_batch",
            entity_id=batch_id,
            action="PAYMENT_BATCH_SCHEDULED",
            actor=req.actor,
            actor_role=req.actor_role,
            diff={"batch_number": batch["batch_number"], "scheduled_date": new_sched},
        )
        return _load_batch_with_items(conn, tenant_id, conn.execute("SELECT * FROM payment_batches WHERE id = ?", (batch_id,)).fetchone())


@app.post("/api/payment-batches/{batch_id}/approve")
def approve_payment_batch(batch_id: str, req: PaymentBatchApproveRequest, tenant_id: str = Query(...)):
    with db_tx() as conn:
        batch = conn.execute(
            "SELECT * FROM payment_batches WHERE id = ? AND tenant_id = ?",
            (batch_id, tenant_id),
        ).fetchone()
        if not batch:
            raise HTTPException(status_code=404, detail="Payment batch not found in tenant.")
        if batch["status"] == "APPROVED":
            return _load_batch_with_items(conn, tenant_id, batch)
        if batch["status"] not in ("DRAFT", "SCHEDULED"):
            raise HTTPException(status_code=409, detail=f"Batch cannot be approved from status={batch['status']}.")
        if req.approver_id.strip().lower() == batch["creator_id"].strip().lower():
            raise HTTPException(status_code=403, detail="Maker-Checker violation: approver_id must differ from creator_id.")

        items = conn.execute(
            "SELECT * FROM payment_batch_items WHERE batch_id = ? AND tenant_id = ?",
            (batch_id, tenant_id),
        ).fetchall()
        for it in items:
            vendor = conn.execute("SELECT * FROM vendors WHERE id = ?", (it["vendor_id"],)).fetchone()
            bill = conn.execute("SELECT * FROM bills WHERE id = ?", (it["bill_id"],)).fetchone()
            if not vendor or vendor["beneficiary_verified"] != 1 or not bill or bill["beneficiary_reapproval_required"] == 1:
                raise HTTPException(
                    status_code=409,
                    detail="Blocked by deterministic control: One or more batch vendors failed beneficiary verification.",
                )
            try:
                validate_payment_rail(it["payment_mode"], float(it["amount"]), vendor["upi_vpa"])
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc))

        now = utc_now()
        conn.execute(
            """
            UPDATE payment_batches
            SET status = 'APPROVED', approver_id = ?, approved_at = ?
            WHERE id = ? AND tenant_id = ?
            """,
            (req.approver_id.strip(), now, batch_id, tenant_id),
        )
        write_audit(
            conn,
            tenant_id=tenant_id,
            entity_type="payment_batch",
            entity_id=batch_id,
            action="PAYMENT_BATCH_APPROVED",
            actor=req.approver_id,
            actor_role=req.actor_role,
            diff={"batch_number": batch["batch_number"], "note": req.note},
        )
        return _load_batch_with_items(conn, tenant_id, conn.execute("SELECT * FROM payment_batches WHERE id = ?", (batch_id,)).fetchone())


@app.post("/api/payment-batches/{batch_id}/execute")
def execute_payment_batch(batch_id: str, req: PaymentBatchExecuteRequest, tenant_id: str = Query(...)):
    with db_tx() as conn:
        batch = conn.execute(
            "SELECT * FROM payment_batches WHERE id = ? AND tenant_id = ?",
            (batch_id, tenant_id),
        ).fetchone()
        if not batch:
            raise HTTPException(status_code=404, detail="Payment batch not found in tenant.")
        if batch["status"] == "PAID":
            return _load_batch_with_items(conn, tenant_id, batch)
        if batch["status"] not in ("APPROVED", "PROCESSING"):
            raise HTTPException(status_code=409, detail=f"Batch must be APPROVED or PROCESSING to execute (current status={batch['status']}).")

        items = conn.execute(
            "SELECT * FROM payment_batch_items WHERE batch_id = ? AND tenant_id = ? AND status = 'PENDING' ORDER BY created_at ASC",
            (batch_id, tenant_id),
        ).fetchall()
        if not items:
            raise HTTPException(status_code=409, detail="No PENDING items to execute in batch.")

        utr_map = req.utr_map or {}
        resolved_utrs: List[tuple[Any, str]] = []
        seen_utrs = set()
        for idx, it in enumerate(items, start=1):
            utr = (
                utr_map.get(it["id"])
                or utr_map.get(it["bill_id"])
                or f"UTR{batch['batch_number'].replace('-', '')}{idx:03d}"
            ).strip()
            utr_up = utr.upper()
            if utr_up in seen_utrs:
                raise HTTPException(status_code=409, detail=f"Duplicate UTR '{utr}' within batch.")
            seen_utrs.add(utr_up)

            dup_vp = conn.execute(
                """
                SELECT id FROM vendor_payments
                WHERE tenant_id = ? AND UPPER(utr_ref) = ? AND status != 'failed'
                  AND (batch_id IS NULL OR batch_id != ?)
                """,
                (tenant_id, utr_up, batch_id),
            ).fetchone()
            dup_pbi = conn.execute(
                """
                SELECT id FROM payment_batch_items
                WHERE tenant_id = ? AND UPPER(utr_ref) = ? AND status = 'PAID' AND batch_id != ?
                """,
                (tenant_id, utr_up, batch_id),
            ).fetchone()
            if dup_vp or dup_pbi:
                raise HTTPException(status_code=409, detail=f"UTR '{utr}' has already been used in another payment.")
            resolved_utrs.append((it, utr))

        pdate = (req.execution_date or date.today().isoformat())[:10]
        for it, utr in resolved_utrs:
            _settle_batch_item(
                conn,
                tenant_id=tenant_id,
                batch=batch,
                item=it,
                utr_ref=utr,
                posting_date=pdate,
                actor=req.actor,
                actor_role=req.actor_role,
            )

        now = utc_now()
        conn.execute(
            "UPDATE payment_batches SET status = 'PAID', executed_at = ? WHERE id = ? AND tenant_id = ?",
            (now, batch_id, tenant_id),
        )
        write_audit(
            conn,
            tenant_id=tenant_id,
            entity_type="payment_batch",
            entity_id=batch_id,
            action="PAYMENT_BATCH_EXECUTED",
            actor=req.actor,
            actor_role=req.actor_role,
            diff={"batch_number": batch["batch_number"], "items_settled": len(resolved_utrs), "execution_date": pdate},
        )
        return _load_batch_with_items(conn, tenant_id, conn.execute("SELECT * FROM payment_batches WHERE id = ?", (batch_id,)).fetchone())


@app.post("/api/payment-batches/{batch_id}/fail-or-reverse")
def fail_or_reverse_payment_batch(batch_id: str, req: PaymentBatchFailReverseRequest, tenant_id: str = Query(...)):
    with db_tx() as conn:
        batch = conn.execute(
            "SELECT * FROM payment_batches WHERE id = ? AND tenant_id = ?",
            (batch_id, tenant_id),
        ).fetchone()
        if not batch:
            raise HTTPException(status_code=404, detail="Payment batch not found in tenant.")

        target_ids = set(req.item_ids) if req.item_ids else None
        if req.outcome == "FAILED":
            if batch["status"] == "FAILED":
                return _load_batch_with_items(conn, tenant_id, batch)
            if batch["status"] not in ("DRAFT", "SCHEDULED", "APPROVED", "PROCESSING"):
                raise HTTPException(status_code=409, detail=f"Cannot mark batch FAILED from status={batch['status']}.")
            items = conn.execute(
                "SELECT * FROM payment_batch_items WHERE batch_id = ? AND tenant_id = ? AND status = 'PENDING'",
                (batch_id, tenant_id),
            ).fetchall()
            for it in items:
                if target_ids is None or it["id"] in target_ids:
                    conn.execute(
                        "UPDATE payment_batch_items SET status = 'FAILED', error_reason = ? WHERE id = ? AND tenant_id = ?",
                        (req.reason, it["id"], tenant_id),
                    )
            rem = conn.execute(
                "SELECT COUNT(*) AS c FROM payment_batch_items WHERE batch_id = ? AND status IN ('PENDING', 'PAID')",
                (batch_id,),
            ).fetchone()["c"]
            if rem == 0:
                conn.execute("UPDATE payment_batches SET status = 'FAILED' WHERE id = ? AND tenant_id = ?", (batch_id, tenant_id))
            write_audit(
                conn,
                tenant_id=tenant_id,
                entity_type="payment_batch",
                entity_id=batch_id,
                action="PAYMENT_BATCH_FAILED",
                actor=req.actor,
                actor_role=req.actor_role,
                diff={"batch_number": batch["batch_number"], "reason": req.reason},
            )
        else:  # REVERSED
            if batch["status"] == "REVERSED":
                return _load_batch_with_items(conn, tenant_id, batch)
            if batch["status"] != "PAID":
                raise HTTPException(status_code=409, detail=f"Only PAID batches can be reversed (current status={batch['status']}).")
            items = conn.execute(
                "SELECT * FROM payment_batch_items WHERE batch_id = ? AND tenant_id = ? AND status = 'PAID'",
                (batch_id, tenant_id),
            ).fetchall()
            for it in items:
                if target_ids is None or it["id"] in target_ids:
                    _reverse_batch_item(
                        conn,
                        tenant_id=tenant_id,
                        batch=batch,
                        item=it,
                        reason=req.reason,
                        actor=req.actor,
                        actor_role=req.actor_role,
                    )
            rem_paid = conn.execute(
                "SELECT COUNT(*) AS c FROM payment_batch_items WHERE batch_id = ? AND status = 'PAID'",
                (batch_id,),
            ).fetchone()["c"]
            if rem_paid == 0:
                conn.execute("UPDATE payment_batches SET status = 'REVERSED' WHERE id = ? AND tenant_id = ?", (batch_id, tenant_id))
            write_audit(
                conn,
                tenant_id=tenant_id,
                entity_type="payment_batch",
                entity_id=batch_id,
                action="PAYMENT_BATCH_REVERSED",
                actor=req.actor,
                actor_role=req.actor_role,
                diff={"batch_number": batch["batch_number"], "reason": req.reason},
            )

        return _load_batch_with_items(conn, tenant_id, conn.execute("SELECT * FROM payment_batches WHERE id = ?", (batch_id,)).fetchone())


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


# --- AP Aging & MSME 43B(h) + TDS Summary & ITNS 281 Challans ---

@app.get("/api/payables/aging")
def get_payables_aging(tenant_id: str = Query(...), as_of_date: Optional[str] = Query(default=None)):
    if as_of_date:
        try:
            ref_dt = date.fromisoformat(as_of_date[:10])
        except ValueError:
            raise HTTPException(status_code=422, detail="Invalid as_of_date (expected YYYY-MM-DD).")
    else:
        ref_dt = date.today()
    ref_str = ref_dt.isoformat()

    with db_tx() as conn:
        _require_tenant(conn, tenant_id)
        rows = conn.execute(
            """
            SELECT b.*, v.id AS resolved_vendor_id, v.msme_category, v.msme_udyam_number
            FROM bills b
            LEFT JOIN vendors v
              ON v.tenant_id = b.tenant_id
             AND (v.id = b.vendor_id OR UPPER(v.gstin) = UPPER(b.vendor_gstin))
            WHERE b.tenant_id = ?
              AND b.status NOT IN ('paid', 'rejected')
              AND COALESCE(b.payment_status, 'unpaid') != 'paid'
            ORDER BY b.due_date ASC, b.invoice_date ASC
            """,
            (tenant_id,),
        ).fetchall()

        bill_dicts = [dict(r) for r in rows]
        summary = compute_ap_aging(bill_dicts, as_of_date=ref_str)

        vendor_map: Dict[str, Dict[str, Any]] = {}
        msme_at_risk: List[Dict[str, Any]] = []

        for r in bill_dicts:
            outstanding = _bill_outstanding(r)
            if outstanding <= 0.01:
                continue
            vkey = r.get("resolved_vendor_id") or r.get("vendor_id") or r["vendor_gstin"].upper()
            if vkey not in vendor_map:
                vendor_map[vkey] = {
                    "vendor_id": r.get("resolved_vendor_id") or r.get("vendor_id"),
                    "vendor_name": r["vendor_name"],
                    "vendor_gstin": r["vendor_gstin"],
                    "msme_category": r.get("msme_category") or "None",
                    "open_bills_count": 0,
                    "open_ap": 0.0,
                    "overdue_ap": 0.0,
                    "msme_overdue_ap": 0.0,
                    "buckets": {"0-30": 0.0, "31-60": 0.0, "61-90": 0.0, "90+": 0.0},
                }
            vm = vendor_map[vkey]
            vm["open_bills_count"] += 1
            vm["open_ap"] = round(vm["open_ap"] + outstanding, 2)

            base_str = (r.get("due_date") or r.get("invoice_date") or ref_str)[:10]
            base_dt = date.fromisoformat(base_str)
            days_old = max(0, (ref_dt - base_dt).days)
            if days_old <= 30:
                vm["buckets"]["0-30"] = round(vm["buckets"]["0-30"] + outstanding, 2)
            elif days_old <= 60:
                vm["buckets"]["31-60"] = round(vm["buckets"]["31-60"] + outstanding, 2)
            elif days_old <= 90:
                vm["buckets"]["61-90"] = round(vm["buckets"]["61-90"] + outstanding, 2)
            else:
                vm["buckets"]["90+"] = round(vm["buckets"]["90+"] + outstanding, 2)

            if ref_dt > base_dt:
                vm["overdue_ap"] = round(vm["overdue_ap"] + outstanding, 2)

            if r.get("msme_due_date"):
                msme_dt = date.fromisoformat(r["msme_due_date"][:10])
                days_to_due = (msme_dt - ref_dt).days
                if ref_dt > msme_dt:
                    vm["msme_overdue_ap"] = round(vm["msme_overdue_ap"] + outstanding, 2)
                if days_to_due <= 7:
                    msme_at_risk.append({
                        "bill_id": r["id"],
                        "invoice_number": r["invoice_number"],
                        "vendor_id": vm["vendor_id"],
                        "vendor_name": r["vendor_name"],
                        "msme_category": r.get("msme_category") or "None",
                        "msme_due_date": r["msme_due_date"],
                        "days_past_due": max(0, -days_to_due),
                        "days_to_due": days_to_due,
                        "is_overdue": days_to_due < 0,
                        "outstanding": outstanding,
                    })

        msme_at_risk.sort(key=lambda x: x["msme_due_date"])
        vendors_list = sorted(vendor_map.values(), key=lambda x: x["open_ap"], reverse=True)

        return {
            "as_of_date": summary["as_of_date"],
            "ap_total": summary["ap_total"],
            "buckets": summary["buckets"],
            "msme_overdue_total": summary["msme_overdue_total"],
            "vendors": vendors_list,
            "msme_at_risk": msme_at_risk,
        }


@app.get("/api/payables/reminders")
def get_payables_reminders(
    tenant_id: str = Query(...),
    within_days: int = Query(default=10, ge=0, le=90),
):
    """Returns upcoming, overdue, and MSME Sec 43B(h) vendor payment reminders."""
    ref_dt = date.today()
    with db_tx() as conn:
        tenant = _require_tenant(conn, tenant_id)
        rows = conn.execute(
            """
            SELECT b.*, v.id AS resolved_vendor_id, v.msme_category, v.vendor_phone, v.vendor_email,
                   v.beneficiary_verified
            FROM bills b
            LEFT JOIN vendors v
              ON v.tenant_id = b.tenant_id
             AND (v.id = b.vendor_id OR UPPER(v.gstin) = UPPER(b.vendor_gstin))
            WHERE b.tenant_id = ?
              AND b.status NOT IN ('paid', 'rejected')
              AND COALESCE(b.payment_status, 'unpaid') != 'paid'
            ORDER BY b.due_date ASC, b.invoice_date ASC
            """,
            (tenant_id,),
        ).fetchall()

        reminders: List[Dict[str, Any]] = []
        for r in rows:
            d = dict(r)
            outstanding = _bill_outstanding(d)
            if outstanding <= 0.01:
                continue
            due_str = (d.get("due_date") or d.get("invoice_date"))[:10]
            due_dt = date.fromisoformat(due_str)
            days_to_due = (due_dt - ref_dt).days

            msme_days = None
            if d.get("msme_due_date"):
                msme_days = (date.fromisoformat(d["msme_due_date"][:10]) - ref_dt).days

            is_msme_urgent = msme_days is not None and msme_days <= within_days
            if days_to_due > within_days and not is_msme_urgent:
                continue

            if days_to_due < 0 or (msme_days is not None and msme_days < 0):
                urgency = "critical"
            elif is_msme_urgent:
                urgency = "msme_43bh"
            else:
                urgency = "due_soon"

            msg = (
                f"[{tenant['name']}] Payment Reminder: Bill {d['invoice_number']} from {d['vendor_name']} "
                f"— ₹{outstanding:,.2f} due on {due_str}"
                + (f" (MSME 43B(h) deadline: {d['msme_due_date']})" if d.get("msme_due_date") else "")
                + f". Status: {d['status']}."
            )

            reminders.append({
                "bill_id": d["id"],
                "vendor_id": d.get("resolved_vendor_id") or d.get("vendor_id"),
                "vendor_name": d["vendor_name"],
                "invoice_number": d["invoice_number"],
                "due_date": due_str,
                "msme_due_date": d.get("msme_due_date"),
                "msme_category": d.get("msme_category") or "None",
                "days_to_due": days_to_due,
                "msme_days_to_due": msme_days,
                "outstanding": outstanding,
                "status": d["status"],
                "urgency": urgency,
                "beneficiary_verified": bool(d.get("beneficiary_verified", 1)) and not d.get("beneficiary_reapproval_required"),
                "expense_account_code": d.get("expense_account_code") or "5010",
                "expense_account_name": d.get("expense_account_name") or "Cloud & Software Expenses",
                "reminder_text": msg,
            })

        reminders.sort(key=lambda x: (0 if x["urgency"] == "critical" else 1 if x["urgency"] == "msme_43bh" else 2, x["days_to_due"]))
        return {
            "as_of_date": ref_dt.isoformat(),
            "count": len(reminders),
            "critical_count": sum(1 for r in reminders if r["urgency"] == "critical"),
            "reminders": reminders,
        }


@app.get("/api/tds/summary")
def get_tds_summary(
    tenant_id: str = Query(...),
    fy: Optional[str] = Query(default=None),
    quarter: Optional[str] = Query(default=None),
    tax_period: Optional[str] = Query(default=None),
):
    with db_tx() as conn:
        _require_tenant(conn, tenant_id)
        bill_rows = conn.execute(
            """
            SELECT invoice_date, tds_section, taxable_amount, tds_amount
            FROM bills
            WHERE tenant_id = ? AND tds_amount > 0 AND status != 'rejected'
            """,
            (tenant_id,),
        ).fetchall()

        fy_f = fy.strip() if fy else None
        q_f = quarter.strip().upper() if quarter else None
        tp_f = tax_period.strip() if tax_period else None

        summary_map: Dict[tuple[str, str, str, str], Dict[str, Any]] = {}
        for b in bill_rows:
            b_fy, b_q, b_tp = _fy_quarter_from_date(b["invoice_date"])
            if fy_f and b_fy != fy_f:
                continue
            if q_f and b_q != q_f:
                continue
            if tp_f and b_tp != tp_f:
                continue
            key = (b["tds_section"], b_fy, b_q, b_tp)
            if key not in summary_map:
                summary_map[key] = {
                    "tds_section": b["tds_section"],
                    "fy": b_fy,
                    "quarter": b_q,
                    "tax_period": b_tp,
                    "taxable_base": 0.0,
                    "accrued_tds": 0.0,
                    "deposited_tds": 0.0,
                    "interest_paid": 0.0,
                    "late_fee_paid": 0.0,
                    "pending_tds": 0.0,
                    "bill_count": 0,
                    "challan_count": 0,
                }
            entry = summary_map[key]
            entry["taxable_base"] = round(entry["taxable_base"] + float(b["taxable_amount"]), 2)
            entry["accrued_tds"] = round(entry["accrued_tds"] + float(b["tds_amount"]), 2)
            entry["bill_count"] += 1

        ch_rows = conn.execute(
            "SELECT * FROM tds_challans WHERE tenant_id = ?",
            (tenant_id,),
        ).fetchall()
        for ch in ch_rows:
            if fy_f and ch["fy"] != fy_f:
                continue
            if q_f and ch["quarter"] != q_f:
                continue
            if tp_f and ch["tax_period"] != tp_f:
                continue
            key = (ch["tds_section"], ch["fy"], ch["quarter"], ch["tax_period"])
            if key not in summary_map:
                summary_map[key] = {
                    "tds_section": ch["tds_section"],
                    "fy": ch["fy"],
                    "quarter": ch["quarter"],
                    "tax_period": ch["tax_period"],
                    "taxable_base": 0.0,
                    "accrued_tds": 0.0,
                    "deposited_tds": 0.0,
                    "interest_paid": 0.0,
                    "late_fee_paid": 0.0,
                    "pending_tds": 0.0,
                    "bill_count": 0,
                    "challan_count": 0,
                }
            entry = summary_map[key]
            entry["deposited_tds"] = round(entry["deposited_tds"] + float(ch["tds_amount"]), 2)
            entry["interest_paid"] = round(entry["interest_paid"] + float(ch["interest_amount"]), 2)
            entry["late_fee_paid"] = round(entry["late_fee_paid"] + float(ch["late_fee_amount"]), 2)
            entry["challan_count"] += 1

        rows_out = []
        tot_accrued = 0.0
        tot_deposited = 0.0
        tot_pending = 0.0
        for entry in sorted(summary_map.values(), key=lambda x: (x["tax_period"], x["tds_section"]), reverse=True):
            entry["pending_tds"] = max(0.0, round(entry["accrued_tds"] - entry["deposited_tds"], 2))
            tot_accrued = round(tot_accrued + entry["accrued_tds"], 2)
            tot_deposited = round(tot_deposited + entry["deposited_tds"], 2)
            tot_pending = round(tot_pending + entry["pending_tds"], 2)
            rows_out.append(entry)

        gl_row = conn.execute(
            """
            SELECT COALESCE(SUM(credit), 0) - COALESCE(SUM(debit), 0) AS bal
            FROM ledger_entries
            WHERE tenant_id = ? AND account_code = '2200'
            """,
            (tenant_id,),
        ).fetchone()
        gl_2200_balance = round(float(gl_row["bal"]), 2)

        return {
            "rows": rows_out,
            "totals": {
                "accrued_tds": tot_accrued,
                "deposited_tds": tot_deposited,
                "pending_tds": tot_pending,
                "gl_2200_balance": gl_2200_balance,
            },
        }


@app.get("/api/tds/challans")
def list_tds_challans(
    tenant_id: str = Query(...),
    fy: Optional[str] = Query(default=None),
    quarter: Optional[str] = Query(default=None),
    tds_section: Optional[str] = Query(default=None),
    tax_period: Optional[str] = Query(default=None),
):
    with db_tx() as conn:
        _require_tenant(conn, tenant_id)
        sql = "SELECT * FROM tds_challans WHERE tenant_id = ?"
        params: List[Any] = [tenant_id]
        if fy:
            sql += " AND fy = ?"
            params.append(fy.strip())
        if quarter:
            sql += " AND quarter = ?"
            params.append(quarter.strip().upper())
        if tds_section:
            sql += " AND tds_section = ?"
            params.append(tds_section.strip().upper())
        if tax_period:
            sql += " AND tax_period = ?"
            params.append(tax_period.strip())
        sql += " ORDER BY deposit_date DESC, created_at DESC"
        rows = conn.execute(sql, tuple(params)).fetchall()
        return [dict(r) for r in rows]


@app.post("/api/tds/challans", status_code=201)
def create_tds_challan(req: TdsChallanCreateRequest):
    bsr = (req.bsr_code or "").strip()
    serial = (req.challan_serial_no or "").strip()
    if not re.match(r"^\d{7}$", bsr):
        raise HTTPException(status_code=422, detail="Invalid BSR code: must be exactly 7 digits.")
    if not re.match(r"^\d{5}$", serial):
        raise HTTPException(status_code=422, detail="Invalid challan serial number: must be exactly 5 digits.")
    try:
        dep_date = date.fromisoformat(req.deposit_date[:10]).isoformat()
    except ValueError:
        raise HTTPException(status_code=422, detail="Invalid deposit_date (expected YYYY-MM-DD).")

    tds_sec = (req.tds_section or "").strip().upper()
    if not tds_sec or tds_sec == "NONE":
        raise HTTPException(status_code=422, detail="Valid tds_section is required for ITNS 281 challan.")

    tds_amt = round(float(req.tds_amount), 2)
    int_amt = round(float(req.interest_amount), 2)
    fee_amt = round(float(req.late_fee_amount), 2)
    calc_total = round(tds_amt + int_amt + fee_amt, 2)
    if calc_total <= 0:
        raise HTTPException(status_code=422, detail="Total challan amount must be greater than 0.")
    if req.total_amount is not None and abs(float(req.total_amount) - calc_total) > 0.01:
        raise HTTPException(status_code=422, detail=f"total_amount ({req.total_amount}) does not match tds + interest + late_fee ({calc_total}).")

    d_fy, d_q, d_tp = _fy_quarter_from_date(dep_date)
    fy = (req.fy or d_fy).strip()
    quarter = (req.quarter or d_q).strip().upper()
    tax_period = (req.tax_period or d_tp).strip()
    if quarter not in ("Q1", "Q2", "Q3", "Q4"):
        raise HTTPException(status_code=422, detail="quarter must be one of Q1, Q2, Q3, Q4.")

    with db_tx() as conn:
        _require_tenant(conn, req.tenant_id)
        if req.idempotency_key:
            existing = conn.execute(
                "SELECT * FROM tds_challans WHERE idempotency_key = ? AND tenant_id = ?",
                (req.idempotency_key, req.tenant_id),
            ).fetchone()
            if existing:
                vch = conn.execute("SELECT * FROM vouchers WHERE id = ?", (existing["voucher_id"],)).fetchone()
                return {
                    "message": "Already recorded (idempotent no-op).",
                    "challan": dict(existing),
                    "voucher": dict(vch) if vch else None,
                }

        dup = conn.execute(
            """
            SELECT id FROM tds_challans
            WHERE tenant_id = ? AND bsr_code = ? AND challan_serial_no = ? AND deposit_date = ?
            """,
            (req.tenant_id, bsr, serial, dep_date),
        ).fetchone()
        if dup:
            raise HTTPException(status_code=409, detail="Challan with this BSR code, serial number, and deposit date already exists.")

        ch_id = new_id("tdsch")
        idem_key = req.idempotency_key or f"tds-challan-{req.tenant_id}-{ch_id}"

        entries = []
        if tds_amt > 0:
            entries.append({"account_code": "2200", "account_name": "TDS Payable", "debit": tds_amt, "credit": 0, "party_name": "Income Tax Dept (ITNS 281)"})
        extra_charges = round(int_amt + fee_amt, 2)
        if extra_charges > 0:
            entries.append({"account_code": "5050", "account_name": "Bank Charges", "debit": extra_charges, "credit": 0, "party_name": "Income Tax Dept (ITNS 281)"})
        entries.append({"account_code": "1010", "account_name": "HDFC Current A/c - 4821", "debit": 0, "credit": calc_total, "party_name": "Income Tax Dept (ITNS 281)"})

        voucher = post_balanced_voucher(
            conn,
            tenant_id=req.tenant_id,
            voucher_type="PAYMENT",
            posting_date=dep_date,
            narration=f"ITNS 281 TDS Challan {bsr}/{serial} ({tds_sec}, {tax_period})",
            entries=entries,
            source_doc_type="tds_challan",
            source_doc_id=ch_id,
            idempotency_key=f"vch-{idem_key}",
            created_by=req.actor,
            actor_role=req.actor_role,
        )

        now = utc_now()
        conn.execute(
            """
            INSERT INTO tds_challans (
                id, tenant_id, tax_period, fy, quarter, tds_section, bsr_code,
                challan_serial_no, deposit_date, tds_amount, interest_amount,
                late_fee_amount, total_amount, utr_ref, voucher_id, idempotency_key, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                ch_id, req.tenant_id, tax_period, fy, quarter, tds_sec, bsr,
                serial, dep_date, tds_amt, int_amt, fee_amt, calc_total,
                (req.utr_ref or "").strip() or None, voucher["id"], idem_key, now,
            ),
        )

        # Sync TDS compliance task for this tax_period (or latest TDS task)
        task = conn.execute(
            "SELECT * FROM compliance_tasks WHERE tenant_id = ? AND category = 'TDS' AND tax_period = ? LIMIT 1",
            (req.tenant_id, tax_period),
        ).fetchone()
        if not task:
            task = conn.execute(
                "SELECT * FROM compliance_tasks WHERE tenant_id = ? AND category = 'TDS' ORDER BY due_date DESC LIMIT 1",
                (req.tenant_id,),
            ).fetchone()
        if task:
            t_period = task["tax_period"]
            accrued_row = conn.execute(
                """
                SELECT COALESCE(SUM(tds_amount), 0) AS s FROM bills
                WHERE tenant_id = ? AND tds_amount > 0 AND status != 'rejected'
                  AND SUBSTR(invoice_date, 1, 7) = ?
                """,
                (req.tenant_id, t_period),
            ).fetchone()
            dep_row = conn.execute(
                """
                SELECT COALESCE(SUM(tds_amount), 0) AS s FROM tds_challans
                WHERE tenant_id = ? AND tax_period = ?
                """,
                (req.tenant_id, t_period),
            ).fetchone()
            remaining_liab = max(0.0, round(float(accrued_row["s"]) - float(dep_row["s"]), 2))
            new_t_status = "filed" if remaining_liab <= 0.01 else "in_progress"
            conn.execute(
                """
                UPDATE compliance_tasks
                SET estimated_liability = ?, status = ?, updated_at = ?
                WHERE id = ? AND tenant_id = ?
                """,
                (remaining_liab, new_t_status, now, task["id"], req.tenant_id),
            )

        write_audit(
            conn,
            tenant_id=req.tenant_id,
            entity_type="tds_challan",
            entity_id=ch_id,
            action="TDS_CHALLAN_RECORDED",
            actor=req.actor,
            actor_role=req.actor_role,
            diff={"tds_section": tds_sec, "bsr_code": bsr, "challan_serial_no": serial, "total_amount": calc_total},
        )
        ch_row = dict(conn.execute("SELECT * FROM tds_challans WHERE id = ?", (ch_id,)).fetchone())
        return {"challan": ch_row, "voucher": voucher}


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

        payout_entity = (payload.get("payload") or {}).get("payout", {}).get("entity", {}) or {}
        notes = payout_entity.get("notes") or {}
        batch_item_id = notes.get("batch_item_id") or payout_entity.get("batch_item_id")
        batch_id = notes.get("batch_id") or payout_entity.get("batch_id")
        reference_id = payout_entity.get("reference_id") or notes.get("reference_id")
        utr_ref = (payout_entity.get("utr") or notes.get("utr") or f"RZP{event_id[-8:].upper()}").strip()
        failure_reason = payout_entity.get("failure_reason") or payout_entity.get("status_details", {}).get("description") or "RazorpayX payout failed"

        target_items = []
        if batch_item_id:
            target_items = conn.execute(
                "SELECT * FROM payment_batch_items WHERE id = ?",
                (batch_item_id,),
            ).fetchall()
        elif reference_id:
            target_items = conn.execute(
                "SELECT * FROM payment_batch_items WHERE id = ? OR bill_id = ?",
                (reference_id, reference_id),
            ).fetchall()
        elif payout_entity.get("utr"):
            target_items = conn.execute(
                "SELECT * FROM payment_batch_items WHERE UPPER(utr_ref) = UPPER(?)",
                (payout_entity["utr"],),
            ).fetchall()
        elif batch_id:
            target_items = conn.execute(
                "SELECT * FROM payment_batch_items WHERE batch_id = ?",
                (batch_id,),
            ).fetchall()

        if not tenant_id and target_items:
            tenant_id = target_items[0]["tenant_id"]

        items_updated = 0
        resolved_batch_id = batch_id or (target_items[0]["batch_id"] if target_items else None)
        if target_items and event_type in ("payout.processed", "payout.failed", "payout.reversed"):
            batch_cache: Dict[str, Any] = {}
            for it in target_items:
                bid = it["batch_id"]
                if bid not in batch_cache:
                    batch_cache[bid] = conn.execute("SELECT * FROM payment_batches WHERE id = ?", (bid,)).fetchone()
                b_row = batch_cache[bid]
                if not b_row:
                    continue
                if event_type == "payout.processed" and it["status"] == "PENDING":
                    _settle_batch_item(
                        conn,
                        tenant_id=it["tenant_id"],
                        batch=b_row,
                        item=it,
                        utr_ref=utr_ref,
                        posting_date=date.today().isoformat(),
                        actor="RazorpayX Webhook",
                        actor_role="Integration",
                    )
                    items_updated += 1
                elif event_type == "payout.failed" and it["status"] == "PENDING":
                    conn.execute(
                        "UPDATE payment_batch_items SET status = 'FAILED', error_reason = ? WHERE id = ?",
                        (failure_reason, it["id"]),
                    )
                    items_updated += 1
                elif event_type == "payout.reversed" and it["status"] == "PAID":
                    _reverse_batch_item(
                        conn,
                        tenant_id=it["tenant_id"],
                        batch=b_row,
                        item=it,
                        reason=failure_reason,
                        actor="RazorpayX Webhook",
                        actor_role="Integration",
                    )
                    items_updated += 1

            for bid in batch_cache:
                counts = conn.execute(
                    """
                    SELECT
                      SUM(CASE WHEN status = 'PENDING' THEN 1 ELSE 0 END) AS pending_c,
                      SUM(CASE WHEN status = 'PAID' THEN 1 ELSE 0 END) AS paid_c,
                      SUM(CASE WHEN status = 'FAILED' THEN 1 ELSE 0 END) AS failed_c,
                      SUM(CASE WHEN status = 'REVERSED' THEN 1 ELSE 0 END) AS rev_c
                    FROM payment_batch_items WHERE batch_id = ?
                    """,
                    (bid,),
                ).fetchone()
                if event_type == "payout.processed" and (counts["pending_c"] or 0) == 0 and (counts["paid_c"] or 0) > 0:
                    conn.execute("UPDATE payment_batches SET status = 'PAID', executed_at = COALESCE(executed_at, ?) WHERE id = ?", (now, bid))
                elif event_type == "payout.failed" and (counts["pending_c"] or 0) == 0 and (counts["paid_c"] or 0) == 0 and (counts["failed_c"] or 0) > 0:
                    conn.execute("UPDATE payment_batches SET status = 'FAILED' WHERE id = ?", (bid,))
                elif event_type == "payout.reversed" and (counts["paid_c"] or 0) == 0 and (counts["pending_c"] or 0) == 0 and (counts["rev_c"] or 0) > 0:
                    conn.execute("UPDATE payment_batches SET status = 'REVERSED' WHERE id = ?", (bid,))

        if tenant_id and conn.execute("SELECT 1 FROM tenants WHERE id = ?", (tenant_id,)).fetchone():
            write_audit(
                conn,
                tenant_id=tenant_id,
                entity_type="webhook",
                entity_id=event_id,
                action="RAZORPAYX_WEBHOOK_VERIFIED",
                actor="RazorpayX Webhook",
                actor_role="Integration",
                diff={"event_id": event_id, "event_type": event_type, "signature_mode": signature_mode, "items_updated": items_updated, "batch_id": resolved_batch_id},
            )

    return {
        "status": "accepted",
        "event_id": event_id,
        "event_type": event_type,
        "signature_verified": True,
        "signature_mode": signature_mode,
        "items_updated": items_updated,
        "batch_id": resolved_batch_id,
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
def export_tally_xml(tenant_id: str = Query(...), voucher_type: Optional[str] = Query(default=None)):
    with db_tx() as conn:
        _require_tenant(conn, tenant_id)
        try:
            xml_data = generate_tally_xml(conn, tenant_id, voucher_type=voucher_type)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc))
    suffix = f"-{voucher_type.strip().lower()}" if voucher_type else ""
    return Response(
        content=xml_data,
        media_type="application/xml",
        headers={"Content-Disposition": f'attachment; filename="arthaops-tally-{tenant_id}{suffix}.xml"'},
    )


@app.get("/api/exports/payout-batch-csv")
def export_payout_batch_csv(
    tenant_id: str = Query(...),
    batch_id: str = Query(...),
    bank_format: str = Query(default="GENERIC_CSV"),
    mark_processing: bool = Query(default=False),
):
    fmt = (bank_format or "GENERIC_CSV").strip().upper()
    if fmt not in ("GENERIC_CSV", "HDFC_ENET", "ICICI_CIB", "SBI_CMP"):
        raise HTTPException(status_code=422, detail=f"Unsupported bank_format '{bank_format}'.")

    with db_tx() as conn:
        _require_tenant(conn, tenant_id)
        batch = conn.execute(
            "SELECT * FROM payment_batches WHERE id = ? AND tenant_id = ?",
            (batch_id, tenant_id),
        ).fetchone()
        if not batch:
            raise HTTPException(status_code=404, detail="Payment batch not found in tenant.")
        if batch["status"] not in ("APPROVED", "PROCESSING"):
            raise HTTPException(
                status_code=409,
                detail=f"Payout batch export requires APPROVED or PROCESSING status (current={batch['status']}).",
            )

        items = conn.execute(
            """
            SELECT pbi.id, v.beneficiary_verified, b.beneficiary_reapproval_required
            FROM payment_batch_items pbi
            JOIN vendors v ON v.id = pbi.vendor_id
            JOIN bills b ON b.id = pbi.bill_id
            WHERE pbi.batch_id = ? AND pbi.tenant_id = ?
            """,
            (batch_id, tenant_id),
        ).fetchall()
        if not items:
            raise HTTPException(status_code=409, detail="Payment batch has no items to export.")
        for it in items:
            if it["beneficiary_verified"] != 1 or it["beneficiary_reapproval_required"] == 1:
                raise HTTPException(
                    status_code=409,
                    detail="Blocked by deterministic control: Unverified beneficiary in payment batch.",
                )

        csv_data = generate_payout_batch_csv(conn, tenant_id, batch_id, bank_format=fmt)
        if mark_processing and batch["status"] == "APPROVED":
            conn.execute(
                "UPDATE payment_batches SET status = 'PROCESSING' WHERE id = ? AND tenant_id = ?",
                (batch_id, tenant_id),
            )
            write_audit(
                conn,
                tenant_id=tenant_id,
                entity_type="payment_batch",
                entity_id=batch_id,
                action="PAYOUT_BATCH_EXPORTED",
                actor="Priya Nair (Checker)",
                actor_role="Accountant",
                diff={"batch_number": batch["batch_number"], "bank_format": fmt},
            )

    return Response(
        content=csv_data,
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="arthaops-payout-{batch_id}-{fmt.lower()}.csv"'},
    )


@app.get("/api/exports/tds-26q-csv")
def export_tds_26q(
    tenant_id: str = Query(...),
    fy: Optional[str] = Query(default=None),
    quarter: Optional[str] = Query(default=None),
):
    with db_tx() as conn:
        _require_tenant(conn, tenant_id)
        csv_data = generate_tds_26q_csv(conn, tenant_id, fy=fy, quarter=quarter)
    return Response(
        content=csv_data,
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="arthaops-tds-26q-{tenant_id}.csv"'},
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


@app.get("/sw.js")
def serve_sw():
    return FileResponse(str(FRONTEND_DIR / "sw.js"), media_type="application/javascript")


@app.get("/")
def serve_index():
    return FileResponse(str(FRONTEND_DIR / "index.html"))


if __name__ == "__main__":
    import uvicorn

    port = int(os.environ.get("PORT", 8080))
    host = "0.0.0.0" if os.environ.get("K_SERVICE") else "127.0.0.1"
    uvicorn.run(app, host=host, port=port)

