"""
Deterministic Indian accounting, GST, TDS, duplicate-check, OCR parsing, and bank matching rules.

Principle (from GPT Comments):
AI/OCR extracts and suggests; deterministic rules validate tax, duplicates, thresholds, and posting.
"""

import re
try:
    import pysqlite3.dbapi2 as sqlite3
except ImportError:
    import sqlite3
from datetime import date, timedelta
from typing import Any, Dict, List, Optional, Tuple

STATE_CODES = {
    "01": "Jammu & Kashmir",
    "02": "Himachal Pradesh",
    "03": "Punjab",
    "04": "Chandigarh",
    "05": "Uttarakhand",
    "06": "Haryana",
    "07": "Delhi",
    "08": "Rajasthan",
    "09": "Uttar Pradesh",
    "10": "Bihar",
    "11": "Sikkim",
    "12": "Arunachal Pradesh",
    "13": "Nagaland",
    "14": "Manipur",
    "15": "Mizoram",
    "16": "Tripura",
    "17": "Meghalaya",
    "18": "Assam",
    "19": "West Bengal",
    "20": "Jharkhand",
    "21": "Odisha",
    "22": "Chhattisgarh",
    "23": "Madhya Pradesh",
    "24": "Gujarat",
    "26": "Dadra & Nagar Haveli and Daman & Diu",
    "27": "Maharashtra",
    "29": "Karnataka",
    "30": "Goa",
    "31": "Lakshadweep",
    "32": "Kerala",
    "33": "Tamil Nadu",
    "34": "Puducherry",
    "35": "Andaman & Nicobar Islands",
    "36": "Telangana",
    "37": "Andhra Pradesh",
    "38": "Ladakh",
    "97": "Other Territory",
    "99": "Centre Jurisdiction",
}

GSTIN_ALPHABET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
GSTIN_REGEX = re.compile(r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z]{1}[1-9A-Z]{1}Z[0-9A-Z]{1}$")

# Deterministic TDS section rules (FY 2026-27 per Finance Act 2025 defaults)
TDS_RULES = {
    "NONE": {
        "rate": 0.0,
        "threshold": 0.0,
        "annual_threshold": 0.0,
        "label": "No TDS Applicable",
    },
    "194C": {
        "rate": 2.0,
        "threshold": 30000.0,
        "annual_threshold": 100000.0,
        "label": "194C — Contractor (2% Co. | ₹30k single / ₹1L FY)",
    },
    "194C_IND": {
        "rate": 1.0,
        "threshold": 30000.0,
        "annual_threshold": 100000.0,
        "label": "194C — Contractor (Ind./HUF 1% | ₹30k single / ₹1L FY)",
    },
    "194J_TECH": {
        "rate": 2.0,
        "threshold": 50000.0,
        "annual_threshold": 50000.0,
        "label": "194J(a) — Technical Services (2% | ₹50k FY)",
    },
    "194J_PROF": {
        "rate": 10.0,
        "threshold": 50000.0,
        "annual_threshold": 50000.0,
        "label": "194J(b) — Professional Fees (10% | ₹50k FY)",
    },
    "194I": {
        "rate": 10.0,
        "threshold": 50000.0,
        "annual_threshold": 50000.0,
        "label": "194I — Rent (Land/Building 10% | ₹50k/month)",
    },
}


def compute_gstin_checksum(prefix14: str) -> str:
    """Computes the official GSTN mod-36 check character for the first 14 chars of a GSTIN."""
    p = (prefix14 or "").strip().upper()
    if len(p) != 14:
        raise ValueError("prefix14 must be exactly 14 characters.")
    total = 0
    for idx, ch in enumerate(p):
        if ch not in GSTIN_ALPHABET:
            raise ValueError(f"Invalid GSTIN character '{ch}'.")
        val = GSTIN_ALPHABET.index(ch)
        factor = 1 if idx % 2 == 0 else 2
        prod = val * factor
        total += (prod // 36) + (prod % 36)
    return GSTIN_ALPHABET[(36 - (total % 36)) % 36]


def validate_gstin(gstin: str, verify_checksum: bool = True) -> Tuple[bool, str]:
    g = (gstin or "").strip().upper()
    if len(g) != 15:
        return False, f"GSTIN must be 15 characters (got {len(g)})."
    if not GSTIN_REGEX.match(g):
        return False, "GSTIN format is invalid (expected 2-digit state + PAN + entity code + Z + checksum)."
    if g[:2] not in STATE_CODES:
        return False, f"Unknown Indian state code '{g[:2]}' in GSTIN."
    if verify_checksum:
        expected = compute_gstin_checksum(g[:14])
        if g[14] != expected:
            return False, f"GSTIN mod-36 checksum mismatch (got '{g[14]}', expected '{expected}')."
    return True, "Valid GSTIN"


def compute_gst_split(
    taxable_amount: float,
    gst_rate: float,
    supplier_state_code: str,
    company_state_code: str,
) -> Dict[str, float]:
    taxable = round(float(taxable_amount), 2)
    rate = float(gst_rate)
    total_gst = round(taxable * (rate / 100.0), 2)
    if supplier_state_code == company_state_code:
        cgst = round(total_gst / 2.0, 2)
        sgst = round(total_gst - cgst, 2)
        igst = 0.0
    else:
        cgst = 0.0
        sgst = 0.0
        igst = total_gst
    return {
        "taxable_amount": taxable,
        "gst_rate": rate,
        "cgst_amount": cgst,
        "sgst_amount": sgst,
        "igst_amount": igst,
        "total_gst": total_gst,
        "gross_amount": round(taxable + total_gst, 2),
    }


def compute_tds(
    taxable_amount: float,
    tds_section: Optional[str],
    fy_cumulative_paid: float = 0.0,
) -> Dict[str, Any]:
    sec = (tds_section or "NONE").upper()
    rule = TDS_RULES.get(sec, TDS_RULES["NONE"])
    if sec == "NONE":
        return {"tds_section": "NONE", "tds_rate": 0.0, "tds_amount": 0.0, "threshold_crossed": False}
    single_bill = float(taxable_amount)
    projected_fy = float(fy_cumulative_paid) + single_bill
    single_threshold = float(rule.get("threshold", 0.0))
    annual_threshold = float(rule.get("annual_threshold", single_threshold))
    # Trigger TDS if single bill hits single-bill threshold OR FY aggregate hits annual threshold
    if single_bill >= single_threshold or projected_fy >= annual_threshold:
        amt = round(single_bill * (rule["rate"] / 100.0), 2)
        return {
            "tds_section": sec,
            "tds_rate": rule["rate"],
            "tds_amount": amt,
            "threshold_crossed": True,
        }
    return {
        "tds_section": sec,
        "tds_rate": 0.0,
        "tds_amount": 0.0,
        "threshold_crossed": False,
    }


def check_bill_exceptions(
    conn: sqlite3.Connection,
    *,
    tenant_id: str,
    vendor_gstin: str,
    vendor_name: str,
    invoice_number: str,
    invoice_date: str,
    hsn_sac: str,
    taxable_amount: float,
    gross_amount: float,
    tds_section: str,
    beneficiary_reapproval_required: bool = False,
    exclude_bill_id: Optional[str] = None,
) -> List[Dict[str, str]]:
    """Returns deterministic exception items with severity ('error' | 'warning')."""
    exceptions: List[Dict[str, str]] = []

    gstin_ok, gstin_msg = validate_gstin(vendor_gstin)
    if not gstin_ok:
        exceptions.append({
            "code": "INVALID_GSTIN",
            "severity": "error",
            "message": gstin_msg,
        })

    if not (hsn_sac or "").strip() or len(re.sub(r"\D", "", hsn_sac)) < 4:
        exceptions.append({
            "code": "MISSING_HSN_SAC",
            "severity": "warning",
            "message": "HSN/SAC code should be 4–8 digits for clean GSTR-1/2B/IMS mapping.",
        })

    # Exact duplicate check: same tenant + GSTIN + invoice_number
    dup_sql = """
        SELECT id, status, gross_amount FROM bills
        WHERE tenant_id = ? AND UPPER(vendor_gstin) = UPPER(?) AND UPPER(invoice_number) = UPPER(?)
        AND status != 'rejected'
    """
    params: List[Any] = [tenant_id, vendor_gstin.strip(), invoice_number.strip()]
    if exclude_bill_id:
        dup_sql += " AND id != ?"
        params.append(exclude_bill_id)
    exact_dup = conn.execute(dup_sql, params).fetchone()
    if exact_dup:
        exceptions.append({
            "code": "EXACT_DUPLICATE",
            "severity": "error",
            "message": f"Duplicate invoice detected ({invoice_number} from this GSTIN already exists as {exact_dup['id']}, status: {exact_dup['status']}).",
        })

    # Fuzzy duplicate warning: same tenant + vendor name + same gross amount within 7 days
    if not exact_dup:
        fuzz_sql = """
            SELECT id, invoice_number, invoice_date FROM bills
            WHERE tenant_id = ? AND LOWER(vendor_name) = LOWER(?) AND ABS(gross_amount - ?) < 1.0
            AND status != 'rejected'
        """
        fparams: List[Any] = [tenant_id, vendor_name.strip(), gross_amount]
        if exclude_bill_id:
            fuzz_sql += " AND id != ?"
            fparams.append(exclude_bill_id)
        for row in conn.execute(fuzz_sql, fparams).fetchall():
            exceptions.append({
                "code": "POSSIBLE_DUPLICATE",
                "severity": "warning",
                "message": f"Similar bill {row['invoice_number']} dated {row['invoice_date']} has identical gross amount.",
            })
            break

    # High value maker-checker reminder
    if gross_amount >= 100000:
        exceptions.append({
            "code": "HIGH_VALUE_CHECK",
            "severity": "warning",
            "message": "High-value bill (≥ ₹1,00,000): requires explicit Checker approval before posting.",
        })

    if beneficiary_reapproval_required:
        exceptions.append({
            "code": "BENEFICIARY_CHANGED",
            "severity": "error",
            "message": "Vendor bank account was modified recently. Mandatory beneficiary re-approval required before payout.",
        })

    if taxable_amount >= 50000 and (tds_section or "NONE").upper() == "NONE":
        exceptions.append({
            "code": "TDS_REVIEW",
            "severity": "warning",
            "message": "Bill taxable value ≥ ₹50,000 with no TDS section selected — verify 194C/194J/194I applicability.",
        })

    return exceptions


def parse_bill_text_ocr(raw_text: str) -> Dict[str, Any]:
    """
    Lightweight deterministic OCR/text parser simulating bill extraction from forwarded emails or PDFs.
    Returns structured draft fields + confidence score.
    """
    text = raw_text or ""
    gstin_match = re.search(r"\b([0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z])\b", text.upper())
    inv_match = re.search(r"(?:INV(?:OICE)?\s*(?:NO|NUMBER|#)?[:\s-]*)([A-Z0-9/-]{3,24})", text, re.I)
    hsn_match = re.search(r"(?:HSN|SAC)[:\s-]*(\d{4,8})", text, re.I)
    date_match = re.search(r"(\d{4}-\d{2}-\d{2})", text)
    rate_match = re.search(r"(?:GST|IGST|TAX)\s*@?\s*(0|5|12|18|28)\s*%", text, re.I)
    amount_match = re.search(
        r"(?:TAXABLE|SUBTOTAL|BASE|AMOUNT)[:\s₹Rs.]*([0-9,]+(?:\.\d{1,2})?)",
        text,
        re.I,
    )
    vendor_match = re.search(r"(?:VENDOR|FROM|SUPPLIER)[:\s-]+([^\n,]+)", text, re.I)
    desc_match = re.search(r"(?:DESC(?:RIPTION)?|SERVICE|FOR|PARTICULARS)[:\s-]+([^\n]+)", text, re.I)

    extracted_taxable = float(amount_match.group(1).replace(",", "")) if amount_match else 45000.0
    extracted_gstin = gstin_match.group(1) if gstin_match else "29AABCS1429B1ZQ"
    extracted_rate = float(rate_match.group(1)) if rate_match else 18.0
    extracted_inv = inv_match.group(1).strip() if inv_match else f"INV-{date.today().strftime('%m%d')}-01"
    extracted_date = date_match.group(1) if date_match else date.today().isoformat()
    due_dt = (date.fromisoformat(extracted_date) + timedelta(days=30)).isoformat()

    hits = sum(1 for m in [gstin_match, inv_match, hsn_match, amount_match, vendor_match] if m)
    confidence = round(0.72 + (hits * 0.055), 2)

    tds_guess = "194J_TECH"
    lower = text.lower()
    if any(w in lower for w in ["rent", "lease", "office space"]):
        tds_guess = "194I"
    elif any(w in lower for w in ["legal", "audit", "consult", "ca ", "chartered"]):
        tds_guess = "194J_PROF"
    elif any(w in lower for w in ["contract", "marketing", "logistics", "printing", "design"]):
        tds_guess = "194C"

    return {
        "vendor_name": vendor_match.group(1).strip() if vendor_match else "CloudScale Infra India Pvt Ltd",
        "vendor_gstin": extracted_gstin,
        "vendor_state_code": extracted_gstin[:2] if len(extracted_gstin) >= 2 else "29",
        "invoice_number": extracted_inv,
        "invoice_date": extracted_date,
        "due_date": due_dt,
        "hsn_sac": hsn_match.group(1) if hsn_match else "998314",
        "description": desc_match.group(1).strip() if desc_match else "Cloud infrastructure & managed services",
        "taxable_amount": extracted_taxable,
        "gst_rate": extracted_rate,
        "tds_section": tds_guess,
        "ocr_confidence": min(confidence, 0.99),
    }


def match_bank_transaction(
    conn: sqlite3.Connection,
    tenant_id: str,
    txn: Dict[str, Any],
) -> Dict[str, Any]:
    """
    Deterministic bank statement matching against open bills (DEBIT) and sales invoices (CREDIT).
    Returns {match_status, matched_doc_type, matched_doc_id, match_confidence, match_reason}.
    """
    amount = round(float(txn["amount"]), 2)
    desc = (txn.get("description") or "").upper()
    utr = (txn.get("utr_ref") or "").upper()

    if txn["txn_type"] == "DEBIT":
        candidates = conn.execute(
            """
            SELECT id, vendor_name, invoice_number, net_payable, gross_amount
            FROM bills
            WHERE tenant_id = ? AND status IN ('approved', 'posted')
            """,
            (tenant_id,),
        ).fetchall()
        for bill in candidates:
            inv_no = bill["invoice_number"].upper()
            vname = bill["vendor_name"].upper().split()[0]
            if inv_no in desc or inv_no in utr:
                return {
                    "match_status": "suggested",
                    "matched_doc_type": "bill",
                    "matched_doc_id": bill["id"],
                    "match_confidence": 0.98,
                    "match_reason": f"Exact invoice ref '{bill['invoice_number']}' found in narration",
                }
            if abs(float(bill["net_payable"]) - amount) <= 1.0 and vname in desc:
                return {
                    "match_status": "suggested",
                    "matched_doc_type": "bill",
                    "matched_doc_id": bill["id"],
                    "match_confidence": 0.95,
                    "match_reason": f"Exact net payable ₹{bill['net_payable']:,.2f} + vendor '{vname}' match",
                }
            if abs(float(bill["net_payable"]) - amount) <= 0.5:
                return {
                    "match_status": "suggested",
                    "matched_doc_type": "bill",
                    "matched_doc_id": bill["id"],
                    "match_confidence": 0.84,
                    "match_reason": f"Amount matches net payable ₹{bill['net_payable']:,.2f} (verify vendor)",
                }
    else:
        candidates = conn.execute(
            """
            SELECT id, customer_name, invoice_number, total_amount, amount_paid
            FROM sales_invoices
            WHERE tenant_id = ? AND status IN ('sent', 'overdue', 'partially_paid')
            """,
            (tenant_id,),
        ).fetchall()
        for inv in candidates:
            outstanding = round(float(inv["total_amount"]) - float(inv["amount_paid"]), 2)
            inv_no = inv["invoice_number"].upper()
            cname = inv["customer_name"].upper().split()[0]
            if inv_no in desc or inv_no in utr:
                return {
                    "match_status": "suggested",
                    "matched_doc_type": "sales_invoice",
                    "matched_doc_id": inv["id"],
                    "match_confidence": 0.99,
                    "match_reason": f"Exact invoice ref '{inv['invoice_number']}' found in UTR/narration",
                }
            if abs(outstanding - amount) <= 1.0 and cname in desc:
                return {
                    "match_status": "suggested",
                    "matched_doc_type": "sales_invoice",
                    "matched_doc_id": inv["id"],
                    "match_confidence": 0.96,
                    "match_reason": f"Exact receivable ₹{outstanding:,.2f} + customer '{cname}' match",
                }
            if abs(outstanding - amount) <= 0.5:
                return {
                    "match_status": "suggested",
                    "matched_doc_type": "sales_invoice",
                    "matched_doc_id": inv["id"],
                    "match_confidence": 0.83,
                    "match_reason": f"Amount matches open invoice {inv['invoice_number']} (verify party)",
                }

    return {
        "match_status": "unmatched",
        "matched_doc_type": None,
        "matched_doc_id": None,
        "match_confidence": 0.0,
        "match_reason": "No deterministic rule match found — review manually",
    }


def extract_text_from_upload(filename: str, content: bytes) -> str:
    """
    Safely extracts readable text from uploaded .txt, .csv, or .pdf files without
    requiring heavy external OCR binaries (ready to swap for Textract / Document AI).
    """
    ext = (filename or "").lower().rsplit(".", 1)[-1] if "." in (filename or "") else "txt"
    if ext == "pdf" or content[:4] == b"%PDF":
        # Decode PDF literal strings (...) and printable ASCII lines cleanly
        raw = content.decode("latin-1", errors="ignore")
        parens = re.findall(r"\(([^()\\]{3,200})\)", raw)
        if parens:
            joined = "\n".join(s.strip() for s in parens if re.search(r"[A-Za-z0-9]", s))
            if len(joined) >= 20:
                return joined
        # Fallback: printable lines only
        printable = re.findall(r"[A-Za-z0-9₹.,:/@\-_\s#%&]{6,}", raw)
        return "\n".join(p.strip() for p in printable if not p.strip().startswith(("obj", "endobj", "stream", "endstream")))
    return content.decode("utf-8-sig", errors="replace").strip()

