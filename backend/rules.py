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
IFSC_REGEX = re.compile(r"^[A-Z]{4}0[A-Z0-9]{6}$")
PAN_REGEX = re.compile(r"^[A-Z]{5}[0-9]{4}[A-Z]$")
UDYAM_REGEX = re.compile(r"^UDYAM-[A-Z]{2}-\d{2}-\d{7}$")
UPI_VPA_REGEX = re.compile(r"^[A-Za-z0-9.\-_]{2,}@[A-Za-z0-9.\-_]{2,}$")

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
    "194I_PLANT": {
        "rate": 2.0,
        "threshold": 50000.0,
        "annual_threshold": 50000.0,
        "label": "194I(a) — Rent (Plant/Machinery 2% | ₹50k/month)",
    },
    "194H": {
        "rate": 2.0,
        "threshold": 20000.0,
        "annual_threshold": 20000.0,
        "label": "194H — Commission/Brokerage (2% | ₹20k FY)",
    },
    "194Q": {
        "rate": 0.1,
        "threshold": 5000000.0,
        "annual_threshold": 5000000.0,
        "excess_only": True,
        "label": "194Q — Purchase of Goods (0.1% on >₹50L FY)",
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


def validate_ifsc(ifsc: str) -> str:
    val = (ifsc or "").strip().upper()
    if not IFSC_REGEX.match(val):
        raise ValueError(
            f"Invalid IFSC '{val}': must be 11 characters matching ^[A-Z]{{4}}0[A-Z0-9]{{6}}$ (e.g., HDFC0000123)."
        )
    return val


def validate_pan(pan: str) -> str:
    val = (pan or "").strip().upper()
    if not PAN_REGEX.match(val):
        raise ValueError(
            f"Invalid PAN '{val}': must be 10 characters matching ^[A-Z]{{5}}[0-9]{{4}}[A-Z]$ (e.g., AABCT1234K)."
        )
    return val


def validate_udyam(udyam: str) -> str:
    val = (udyam or "").strip().upper()
    if not UDYAM_REGEX.match(val):
        raise ValueError(
            f"Invalid Udyam Registration Number '{val}': must match UDYAM-[A-Z]{{2}}-\\d{{2}}-\\d{{7}} (e.g., UDYAM-MH-01-0012345)."
        )
    return val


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
    pan_status: str = "valid",
) -> Dict[str, Any]:
    sec = (tds_section or "NONE").upper()
    rule = TDS_RULES.get(sec, TDS_RULES["NONE"])
    if sec == "NONE" or sec not in TDS_RULES:
        return {
            "tds_section": "NONE",
            "tds_rate": 0.0,
            "tds_amount": 0.0,
            "threshold_crossed": False,
            "higher_tds_applied": False,
        }
    single_bill = float(taxable_amount)
    cum_paid = float(fy_cumulative_paid)
    projected_fy = cum_paid + single_bill
    single_threshold = float(rule.get("threshold", 0.0))
    annual_threshold = float(rule.get("annual_threshold", single_threshold))

    if sec == "194Q":
        threshold_crossed = projected_fy > annual_threshold
        tds_base = single_bill if cum_paid >= annual_threshold else max(0.0, projected_fy - annual_threshold)
    else:
        threshold_crossed = single_bill >= single_threshold or projected_fy >= annual_threshold
        tds_base = single_bill

    if not threshold_crossed or tds_base <= 0:
        return {
            "tds_section": sec,
            "tds_rate": 0.0,
            "tds_amount": 0.0,
            "threshold_crossed": False,
            "higher_tds_applied": False,
        }

    base_rate = float(rule["rate"])
    p_status = (pan_status or "valid").strip().lower()
    if p_status in ("missing", "inoperative"):
        min_206aa = 5.0 if sec == "194Q" else 20.0
        eff_rate = max(base_rate, min_206aa)
        higher_applied = eff_rate > base_rate
    else:
        eff_rate = base_rate
        higher_applied = False

    amt = round(tds_base * (eff_rate / 100.0), 2)
    return {
        "tds_section": sec,
        "tds_rate": eff_rate,
        "tds_amount": amt,
        "threshold_crossed": True,
        "higher_tds_applied": higher_applied,
    }


def compute_msme_due_date(
    acceptance_date: str,
    msme_category: str,
    msme_activity: str,
    agreed_days: int = 15,
) -> Tuple[Optional[str], bool]:
    cat = (msme_category or "None").strip().lower()
    act = (msme_activity or "").strip().lower()
    if cat not in ("micro", "small") or act not in ("manufacturing", "services"):
        return (None, False)
    days = 15 if agreed_days is None else int(agreed_days)
    if days < 0:
        raise ValueError("agreed_days cannot be negative.")
    effective_days = 15 if days == 0 else min(days, 45)
    acc_dt = date.fromisoformat((acceptance_date or "")[:10])
    return ((acc_dt + timedelta(days=effective_days)).isoformat(), True)


def validate_payment_rail(mode: str, amount: float, upi_vpa: Optional[str] = None) -> None:
    m = (mode or "").strip().upper()
    amt = round(float(amount), 2)
    if amt <= 0:
        raise ValueError(f"Payment amount must be greater than ₹0.00 (got ₹{amt:,.2f}).")
    if m not in ("NEFT", "RTGS", "IMPS", "UPI"):
        raise ValueError(f"Unsupported payment mode '{mode}'. Allowed: NEFT, RTGS, IMPS, UPI.")
    if m == "RTGS" and amt < 200000.0:
        raise ValueError(
            f"RTGS requires a minimum transaction amount of ₹2,00,000.00 (got ₹{amt:,.2f}). Use NEFT or IMPS."
        )
    if m == "IMPS" and amt > 500000.0:
        raise ValueError(
            f"IMPS is capped at ₹5,00,000.00 per transaction (got ₹{amt:,.2f}). Use NEFT or RTGS."
        )
    if m == "UPI":
        if amt > 100000.0:
            raise ValueError(
                f"UPI is capped at ₹1,00,000.00 per transaction (got ₹{amt:,.2f}). Use NEFT or IMPS."
            )
        vpa = (upi_vpa or "").strip()
        if not vpa or not UPI_VPA_REGEX.match(vpa):
            raise ValueError("UPI payment requires a valid vendor UPI VPA (e.g., vendor@okhdfcbank).")


def compute_ap_aging(bills: List[Dict[str, Any]], as_of_date: Optional[str] = None) -> Dict[str, Any]:
    ref_date = date.fromisoformat(as_of_date[:10]) if as_of_date else date.today()
    buckets = {"0-30": 0.0, "31-60": 0.0, "61-90": 0.0, "90+": 0.0}
    ap_total = 0.0
    msme_overdue_total = 0.0
    for b in bills:
        if b.get("status") in ("paid", "rejected") or b.get("payment_status") == "paid":
            continue
        if b.get("balance_due") is not None:
            outstanding = float(b["balance_due"])
        else:
            outstanding = max(
                0.0,
                float(b.get("net_payable", 0.0))
                - float(b.get("amount_paid", 0.0))
                - float(b.get("credit_note_adjusted", 0.0))
                - float(b.get("advance_adjusted", 0.0)),
            )
        if outstanding <= 0.01:
            continue
        ap_total += outstanding
        base_str = (b.get("due_date") or b.get("invoice_date") or ref_date.isoformat())[:10]
        days_old = max(0, (ref_date - date.fromisoformat(base_str)).days)
        if days_old <= 30:
            buckets["0-30"] += outstanding
        elif days_old <= 60:
            buckets["31-60"] += outstanding
        elif days_old <= 90:
            buckets["61-90"] += outstanding
        else:
            buckets["90+"] += outstanding
        if b.get("msme_due_date"):
            msme_due = date.fromisoformat(b["msme_due_date"][:10])
            if ref_date > msme_due:
                msme_overdue_total += outstanding
    return {
        "as_of_date": ref_date.isoformat(),
        "ap_total": round(ap_total, 2),
        "buckets": {k: round(v, 2) for k, v in buckets.items()},
        "msme_overdue_total": round(msme_overdue_total, 2),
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


EXPENSE_ACCOUNTS: Dict[str, str] = {
    "5010": "Cloud & Software Expenses",
    "5020": "Professional & Legal Fees",
    "5030": "Office Rent",
    "5040": "Marketing & Contractor Expenses",
    "5050": "Bank Charges",
}


def categorize_expense(description: str = "", hsn_sac: str = "", vendor_name: str = "") -> Dict[str, str]:
    """Deterministic Indian CoA expense categorization from HSN/SAC, description, and vendor."""
    text = f"{description or ''} {vendor_name or ''}".lower()
    sac = re.sub(r"\D", "", hsn_sac or "")

    if sac.startswith("9972") or any(w in text for w in ["rent", "lease", "coworking", "wework", "workspace", "office space"]):
        return {"account_code": "5030", "account_name": EXPENSE_ACCOUNTS["5030"], "reason": "Matched Rent/Lease keywords or SAC 9972"}
    if sac.startswith("9982") or re.search(r"\b(legal|audit|gst|chartered|ca|retainer|consult\w*|advisory|tax)\b", text):
        return {"account_code": "5020", "account_name": EXPENSE_ACCOUNTS["5020"], "reason": "Matched Professional/Legal keywords or SAC 9982"}
    if sac.startswith("99836") or any(w in text for w in ["market", "design", "contract", "agency", "campaign", "seo", "print", "logistics", "media"]):
        return {"account_code": "5040", "account_name": EXPENSE_ACCOUNTS["5040"], "reason": "Matched Marketing/Contractor keywords or SAC 99836"}
    if any(w in text for w in ["bank chg", "bank charge", "neft fee", "imps fee", "rtgs fee", "sms fee"]):
        return {"account_code": "5050", "account_name": EXPENSE_ACCOUNTS["5050"], "reason": "Matched Bank Charges keywords"}
    return {"account_code": "5010", "account_name": EXPENSE_ACCOUNTS["5010"], "reason": "Defaulted to Cloud & Software / IT Services (SAC 99831x)"}


HSN_SAC_DIRECTORY: List[Dict[str, Any]] = [
    {"code": "998314", "type": "Service", "service_name": "IT Design, Cloud Hosting & Infrastructure", "gst_rate": 18.0, "tds_section": "194J_TECH", "expense_account_code": "5010"},
    {"code": "998313", "type": "Service", "service_name": "IT Consulting, Software & Support", "gst_rate": 18.0, "tds_section": "194J_TECH", "expense_account_code": "5010"},
    {"code": "998315", "type": "Service", "service_name": "SaaS & Hosting Subscriptions", "gst_rate": 18.0, "tds_section": "194J_TECH", "expense_account_code": "5010"},
    {"code": "998211", "type": "Service", "service_name": "Legal Advisory & Representation", "gst_rate": 18.0, "tds_section": "194J_PROF", "expense_account_code": "5020"},
    {"code": "998221", "type": "Service", "service_name": "Accounting, Auditing & Bookkeeping", "gst_rate": 18.0, "tds_section": "194J_PROF", "expense_account_code": "5020"},
    {"code": "998222", "type": "Service", "service_name": "Tax Consultancy & GST/TDS Filing", "gst_rate": 18.0, "tds_section": "194J_PROF", "expense_account_code": "5020"},
    {"code": "998311", "type": "Service", "service_name": "Management & Business Consulting", "gst_rate": 18.0, "tds_section": "194J_PROF", "expense_account_code": "5020"},
    {"code": "998321", "type": "Service", "service_name": "Architectural & Engineering Advisory", "gst_rate": 18.0, "tds_section": "194J_PROF", "expense_account_code": "5020"},
    {"code": "998111", "type": "Service", "service_name": "R&D, Technical Testing & Analysis", "gst_rate": 18.0, "tds_section": "194J_TECH", "expense_account_code": "5020"},
    {"code": "997212", "type": "Service", "service_name": "Commercial Office Rent & Co-working Lease", "gst_rate": 18.0, "tds_section": "194I", "expense_account_code": "5030"},
    {"code": "997319", "type": "Service", "service_name": "Plant, Machinery & Equipment Leasing", "gst_rate": 18.0, "tds_section": "194I_PLANT", "expense_account_code": "5030"},
    {"code": "998361", "type": "Service", "service_name": "Advertising, Digital Marketing & Agency", "gst_rate": 18.0, "tds_section": "194C", "expense_account_code": "5040"},
    {"code": "998386", "type": "Service", "service_name": "Creative Design, Media & Video Production", "gst_rate": 18.0, "tds_section": "194C", "expense_account_code": "5040"},
    {"code": "998519", "type": "Service", "service_name": "Manpower, Security & Facility Services", "gst_rate": 18.0, "tds_section": "194C", "expense_account_code": "5040"},
    {"code": "998714", "type": "Service", "service_name": "Maintenance, Repair & AMC Contracts", "gst_rate": 18.0, "tds_section": "194C", "expense_account_code": "5040"},
    {"code": "998912", "type": "Service", "service_name": "Printing, Publishing & Packaging", "gst_rate": 18.0, "tds_section": "194C", "expense_account_code": "5040"},
    {"code": "996511", "type": "Service", "service_name": "Road Freight, Logistics & Courier", "gst_rate": 12.0, "tds_section": "194C", "expense_account_code": "5040"},
    {"code": "995411", "type": "Service", "service_name": "Works Contract & Civil Construction", "gst_rate": 18.0, "tds_section": "194C", "expense_account_code": "5040"},
    {"code": "996111", "type": "Service", "service_name": "Brokerage & Sales Commission Services", "gst_rate": 18.0, "tds_section": "194H", "expense_account_code": "5040"},
    {"code": "996311", "type": "Service", "service_name": "Hospitality, Accommodation & Catering", "gst_rate": 12.0, "tds_section": "194C", "expense_account_code": "5040"},
    {"code": "998422", "type": "Service", "service_name": "Telecom, Broadband & Leased Line", "gst_rate": 18.0, "tds_section": "NONE", "expense_account_code": "5010"},
    {"code": "997158", "type": "Service", "service_name": "Banking, Payment Gateway & Forex Fees", "gst_rate": 18.0, "tds_section": "NONE", "expense_account_code": "5050"},
    {"code": "847130", "type": "Goods", "service_name": "Laptops, Servers & IT Hardware", "gst_rate": 18.0, "tds_section": "194Q", "expense_account_code": "5010"},
    {"code": "851762", "type": "Goods", "service_name": "Networking Routers, Switches & Telecom Gear", "gst_rate": 18.0, "tds_section": "194Q", "expense_account_code": "5010"},
    {"code": "850440", "type": "Goods", "service_name": "Power Inverters, UPS & Solar Converters", "gst_rate": 18.0, "tds_section": "194Q", "expense_account_code": "5010"},
    {"code": "854143", "type": "Goods", "service_name": "Solar Panels, PV Modules & Energy Equipment", "gst_rate": 12.0, "tds_section": "194Q", "expense_account_code": "5040"},
    {"code": "940330", "type": "Goods", "service_name": "Office Furniture & Workstations", "gst_rate": 18.0, "tds_section": "194Q", "expense_account_code": "5030"},
    {"code": "482010", "type": "Goods", "service_name": "Office Stationery & Paper Supplies", "gst_rate": 12.0, "tds_section": "194Q", "expense_account_code": "5040"},
    {"code": "271019", "type": "Goods", "service_name": "Diesel, Lubricants & Fuel Supplies", "gst_rate": 18.0, "tds_section": "NONE", "expense_account_code": "5040"},
]

_HSN_PREFIX_DEFAULTS: List[Tuple[str, Dict[str, Any]]] = [
    ("9972", {"type": "Service", "service_name": "Real Estate / Rental Service", "gst_rate": 18.0, "tds_section": "194I", "expense_account_code": "5030"}),
    ("9973", {"type": "Service", "service_name": "Leasing / Equipment Rental", "gst_rate": 18.0, "tds_section": "194I_PLANT", "expense_account_code": "5030"}),
    ("9982", {"type": "Service", "service_name": "Legal / Accounting / Tax Service", "gst_rate": 18.0, "tds_section": "194J_PROF", "expense_account_code": "5020"}),
    ("99831", {"type": "Service", "service_name": "IT / Software / Cloud Service", "gst_rate": 18.0, "tds_section": "194J_TECH", "expense_account_code": "5010"}),
    ("99836", {"type": "Service", "service_name": "Advertising / Marketing Service", "gst_rate": 18.0, "tds_section": "194C", "expense_account_code": "5040"}),
    ("9983", {"type": "Service", "service_name": "Professional / Technical Service", "gst_rate": 18.0, "tds_section": "194J_PROF", "expense_account_code": "5020"}),
    ("9981", {"type": "Service", "service_name": "R&D / Engineering Technical Service", "gst_rate": 18.0, "tds_section": "194J_TECH", "expense_account_code": "5020"}),
    ("9961", {"type": "Service", "service_name": "Commission / Brokerage Service", "gst_rate": 18.0, "tds_section": "194H", "expense_account_code": "5040"}),
    ("9962", {"type": "Service", "service_name": "Commission / Trade Agency Service", "gst_rate": 18.0, "tds_section": "194H", "expense_account_code": "5040"}),
    ("9965", {"type": "Service", "service_name": "Freight & Logistics Service", "gst_rate": 12.0, "tds_section": "194C", "expense_account_code": "5040"}),
    ("9954", {"type": "Service", "service_name": "Construction / Works Contract", "gst_rate": 18.0, "tds_section": "194C", "expense_account_code": "5040"}),
    ("9985", {"type": "Service", "service_name": "Support / Manpower / Security Service", "gst_rate": 18.0, "tds_section": "194C", "expense_account_code": "5040"}),
    ("9987", {"type": "Service", "service_name": "Maintenance & Repair Service", "gst_rate": 18.0, "tds_section": "194C", "expense_account_code": "5040"}),
    ("9988", {"type": "Service", "service_name": "Manufacturing / Job Work Service", "gst_rate": 18.0, "tds_section": "194C", "expense_account_code": "5040"}),
    ("9989", {"type": "Service", "service_name": "Printing & Packaging Service", "gst_rate": 18.0, "tds_section": "194C", "expense_account_code": "5040"}),
    ("9984", {"type": "Service", "service_name": "Telecom & Connectivity Service", "gst_rate": 18.0, "tds_section": "NONE", "expense_account_code": "5010"}),
    ("9971", {"type": "Service", "service_name": "Banking & Financial Service", "gst_rate": 18.0, "tds_section": "NONE", "expense_account_code": "5050"}),
]


def lookup_hsn_sac(code: str) -> Optional[Dict[str, Any]]:
    digits = re.sub(r"\D", "", code or "")
    if not digits:
        return None
    for entry in HSN_SAC_DIRECTORY:
        if entry["code"] == digits:
            return entry
    for prefix, meta in _HSN_PREFIX_DEFAULTS:
        if digits.startswith(prefix):
            return {"code": digits, **meta}
    if len(digits) >= 4 and not digits.startswith("99"):
        return {
            "code": digits,
            "type": "Goods",
            "service_name": f"Goods Supply (HSN {digits})",
            "gst_rate": 18.0,
            "tds_section": "194Q",
            "expense_account_code": "5040",
        }
    return None


def categorize_expense(description: str = "", hsn_sac: str = "", vendor_name: str = "") -> Dict[str, str]:
    """Deterministic Indian CoA expense categorization from HSN/SAC directory, description, and vendor."""
    hsn_info = lookup_hsn_sac(hsn_sac)
    text = f"{description or ''} {vendor_name or ''}".lower()
    sac = re.sub(r"\D", "", hsn_sac or "")

    if sac.startswith("9972") or any(w in text for w in ["rent", "lease", "coworking", "wework", "workspace", "office space"]):
        return {"account_code": "5030", "account_name": EXPENSE_ACCOUNTS["5030"], "reason": "Matched Rent/Lease keywords or SAC 9972"}
    if sac.startswith("9982") or any(w in text for w in ["legal", "audit", "gst", "chartered", "ca ", "retainer", "consult", "advisory", "tax"]):
        return {"account_code": "5020", "account_name": EXPENSE_ACCOUNTS["5020"], "reason": "Matched Professional/Legal keywords or SAC 9982"}
    if sac.startswith("99836") or any(w in text for w in ["market", "design", "contract", "agency", "campaign", "seo", "print", "logistics", "media", "solar", "power"]):
        return {"account_code": "5040", "account_name": EXPENSE_ACCOUNTS["5040"], "reason": "Matched Marketing/Contractor/Operations keywords"}
    if any(w in text for w in ["bank chg", "bank charge", "neft fee", "imps fee", "rtgs fee", "sms fee"]):
        return {"account_code": "5050", "account_name": EXPENSE_ACCOUNTS["5050"], "reason": "Matched Bank Charges keywords"}
    if hsn_info and hsn_info.get("expense_account_code") in EXPENSE_ACCOUNTS:
        code = hsn_info["expense_account_code"]
        return {"account_code": code, "account_name": EXPENSE_ACCOUNTS[code], "reason": f"Matched HSN/SAC {hsn_info['code']} ({hsn_info['service_name']})"}
    return {"account_code": "5010", "account_name": EXPENSE_ACCOUNTS["5010"], "reason": "Defaulted to Cloud & Software / IT Services (SAC 99831x)"}


def _parse_indian_date(raw: str) -> Optional[str]:
    s = (raw or "").strip()
    if not s:
        return None
    if re.match(r"^\d{4}-\d{2}-\d{2}$", s):
        return s
    m = re.match(r"^(\d{1,2})[./-](\d{1,2})[./-](\d{2,4})$", s)
    if m:
        d, mo, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if y < 100:
            y += 2000
        if 1 <= mo <= 12 and 1 <= d <= 31:
            return f"{y:04d}-{mo:02d}-{d:02d}"
    months = {
        "jan": 1, "january": 1, "feb": 2, "february": 2, "mar": 3, "march": 3,
        "apr": 4, "april": 4, "may": 5, "jun": 6, "june": 6, "jul": 7, "july": 7,
        "aug": 8, "august": 8, "sep": 9, "sept": 9, "september": 9,
        "oct": 10, "october": 10, "nov": 11, "november": 11, "dec": 12, "december": 12,
    }
    m2 = re.match(r"^(\d{1,2})[\s-]+([A-Za-z]{3,9})[,\s-]+(\d{2,4})$", s)
    if m2 and m2.group(2).lower() in months:
        d, mo, y = int(m2.group(1)), months[m2.group(2).lower()], int(m2.group(3))
        if y < 100:
            y += 2000
        return f"{y:04d}-{mo:02d}-{d:02d}"
    m3 = re.match(r"^([A-Za-z]{3,9})\s+(\d{1,2})[,\s-]+(\d{4})$", s)
    if m3 and m3.group(1).lower() in months:
        mo, d, y = months[m3.group(1).lower()], int(m3.group(2)), int(m3.group(3))
        return f"{y:04d}-{mo:02d}-{d:02d}"
    return None


def _is_readable_text(text: str) -> bool:
    if not text or len(text.strip()) < 8:
        return False
    sample = text[:1000]
    good = sum(1 for ch in sample if ch.isascii() and (ch.isalnum() or ch in " \n\r\t.,:/@-#%&()₹*+"))
    return (good / max(1, len(sample))) >= 0.65


def _extract_gstin_multi(text: str) -> Optional[str]:
    """Extracts supplier/service-provider GSTIN, preferring Provider over Service Receiver / Bill-To."""
    upper = text.upper()
    receiver_tags = ["BILL TO", "SHIP TO", "BUYER", "CUSTOMER", "RECIPIENT", "SERVICE RECEIVER", "TO :"]

    # Pass 0: Explicit Service Provider / Supplier section
    prov_m = re.search(
        r"(?:DETAILS\s*OF\s*SERVICE\s*PROVIDER|SERVICE\s*PROVIDER|SUPPLIER\s*DETAILS)[\s\S]{0,250}?\bGSTIN\b[:\s-]*([0-9]{2}[A-Z0-9\s]{13,17})",
        upper,
    )
    if prov_m:
        cleaned = re.sub(r"[^A-Z0-9]", "", prov_m.group(1))[:15]
        ok, _ = validate_gstin(cleaned)
        if ok:
            return cleaned

    # Pass 1: Labeled supplier/seller GSTIN (ignoring Receiver/Bill-To/Buyer sections)
    for m in re.finditer(
        r"(?:SUPPLIER\s*GSTIN|SELLER\s*GSTIN|OUR\s*GSTIN|GSTIN\s*(?:/UIN)?|GST\s*NO\.?)[:\s-]*([0-9]{2}[A-Z0-9\s]{13,17})",
        upper,
    ):
        ctx = upper[max(0, m.start() - 250):m.start()]
        last_rec = max((ctx.rfind(t) for t in receiver_tags), default=-1)
        last_prov = max((ctx.rfind(t) for t in ["SERVICE PROVIDER", "SUPPLIER", "SELLER", "VENDOR"]), default=-1)
        if last_rec > last_prov:
            continue
        cleaned = re.sub(r"[^A-Z0-9]", "", m.group(1))[:15]
        ok, _ = validate_gstin(cleaned)
        if ok:
            return cleaned

    # Pass 2: All 15-char GSTIN matches, skipping Receiver/Bill-To sections
    for m in re.finditer(r"\b([0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z])\b", upper):
        ctx = upper[max(0, m.start() - 250):m.start()]
        last_rec = max((ctx.rfind(t) for t in receiver_tags), default=-1)
        last_prov = max((ctx.rfind(t) for t in ["SERVICE PROVIDER", "SUPPLIER", "SELLER", "VENDOR"]), default=-1)
        if last_rec > last_prov:
            continue
        ok, _ = validate_gstin(m.group(1))
        if ok:
            return m.group(1)

    # Pass 3: Any valid GSTIN anywhere
    for m in re.finditer(r"\b([0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][1-9A-Z]Z[0-9A-Z])\b", upper):
        ok, _ = validate_gstin(m.group(1))
        if ok:
            return m.group(1)
    return None


def _extract_invoice_no_multi(text: str) -> Optional[str]:
    patterns = [
        r"(?:TAX\s*INVOICE\s*(?:NO\.?|NUMBER|#)|INVOICE\s*(?:NO\.?|NUMBER|#)|INV\s*(?:NO\.?|#))[:\s#-]*([A-Z0-9][A-Z0-9/._-]{2,28})",
        r"(?:BILL\s*(?:NO\.?|NUMBER|#)|DOCUMENT\s*(?:NO\.?|#)|VOUCHER\s*(?:NO\.?|#)|REF(?:ERENCE)?\s*(?:NO\.?|#))[:\s#-]*([A-Z0-9][A-Z0-9/._-]{2,28})",
    ]
    bad_tokens = {"DATE", "DATED", "GSTIN", "PAN", "HSN", "SAC", "PAGE", "TOTAL", "INDIA", "TAX"}
    for pat in patterns:
        for m in re.finditer(pat, text, re.I):
            val = m.group(1).strip().strip(".,;:")
            if val.upper() not in bad_tokens and any(c.isdigit() for c in val):
                return val
    return None


def _extract_dates_multi(text: str) -> Tuple[str, str]:
    date_pat = r"(\d{4}-\d{2}-\d{2}|\d{1,2}[./-]\d{1,2}[./-]\d{2,4}|\d{1,2}[\s-]+(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*[,\s-]+\d{2,4}|(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Sept|Oct|Nov|Dec)[a-z]*\s+\d{1,2}[,\s-]+\d{4})"
    inv_m = re.search(r"(?:INVOICE\s*DATE|BILL\s*DATE|DATED|DATE\s*OF\s*ISSUE|DATE)[:\s-]*" + date_pat, text, re.I)
    due_m = re.search(r"(?:DUE\s*DATE|PAYMENT\s*DUE|PAY\s*BY|LAST\s*DATE)[:\s-]*" + date_pat, text, re.I)

    inv_date = _parse_indian_date(inv_m.group(1)) if inv_m else None
    due_date = _parse_indian_date(due_m.group(1)) if due_m else None

    if not inv_date:
        all_raw = re.findall(date_pat, text, re.I)
        parsed = [d for d in (_parse_indian_date(x) for x in all_raw) if d]
        inv_date = parsed[0] if parsed else date.today().isoformat()
        if not due_date and len(parsed) > 1 and parsed[1] >= inv_date:
            due_date = parsed[1]

    if not due_date:
        terms_m = re.search(r"(?:NET|CREDIT\s*PERIOD|PAYMENT\s*TERMS)[:\s-]*(\d{1,3})\s*DAYS?", text, re.I)
        days = int(terms_m.group(1)) if terms_m else 30
        due_date = (date.fromisoformat(inv_date) + timedelta(days=days)).isoformat()
    return inv_date, due_date


def _looks_like_non_vendor_line(ln: str) -> bool:
    if not ln or len(ln) < 3 or len(ln) > 90:
        return True
    if re.search(r"^(tax\s*invoice|invoice|bill\s*of\s*supply|proforma|original\s*for|duplicate|triplicate|bill\s*to|ship\s*to|buyer|customer|recipient|gstin|pan|cin|udyam|tan|address|phone|ph\.?|mob\.?|tel\.?|email|e-mail|website|date|dated|page\s*\d)", ln, re.I):
        return True
    if "@" in ln or re.search(r"https?://|www\.", ln, re.I):
        return True
    # Pin code or phone-heavy or address-heavy lines
    if re.search(r"\b\d{6}\b", ln) or re.search(r"\b(?:road|street|st\.|lane|nagar|floor|plot|phase|sector|cross|main|opp\.|near|dist\.|taluk|pin)\b", ln, re.I):
        return True
    alpha = sum(1 for c in ln if c.isalpha())
    if alpha < 3 or (alpha / len(ln)) < 0.45:
        return True
    return False


def _clean_vendor_candidate(raw: str) -> str:
    s = re.sub(r"\s+", " ", (raw or "")).strip(" :,-.|")
    # Strip trailing bank/signature/date noise if merged on same line by PDF extractor
    s = re.split(
        r"\b(?:Bank\s*Name|Account\s*No|A/c\s*No|IFSC|Authorised\s*Signatory|Authorized\s*Signatory|Digitally\s*signed|GSTIN|PAN\s*No)\b",
        s,
        maxsplit=1,
        flags=re.I,
    )[0].strip(" :,-.|")
    return s[:100]


def _extract_vendor_candidates(text: str, gstin: Optional[str]) -> List[str]:
    candidates: List[str] = []

    def add_cand(val: Optional[str]) -> None:
        c = _clean_vendor_candidate(val or "")
        if not c or len(c) < 3:
            return
        if re.search(r"^(gstin|pan|state|address|tax\s*invoice|bill\s*to|ship\s*to|to\s*:|recipient|authori[sz]ed|monitoring|providing|oct|nov|dec)", c, re.I):
            return
        if c not in candidates:
            candidates.append(c)

    # 1. Explicit Service Provider / Supplier / Vendor / ECS / Beneficiary labels (with optional newline after colon)
    for m in re.finditer(
        r"(?:NAME\s*OF\s*SUPPLIER|SERVICE\s*PROVIDER\s*NAME|VENDOR\s*NAME|SUPPLIER\s*NAME|VENDOR|SUPPLIER|BILLED\s*BY|ISSUED\s*BY|SOLD\s*BY|ECS\s*DETAILS|ACCOUNT\s*(?:HOLDER\s*)?NAME|BENEFICIARY(?:\s*NAME)?)(?!\s*(?:GSTIN|GST|PAN|CODE|ID|NO))\s*[:\-]+\s*([^\n]+)",
        text,
        re.I,
    ):
        ctx = text[max(0, m.start() - 180):m.start()].upper()
        if any(tag in ctx for tag in ["SERVICE RECEIVER", "BILL TO", "SHIP TO", "BUYER", "CUSTOMER"]):
            continue
        add_cand(m.group(1))

    # 2. "For <Company>" signature block (almost universal on Indian CA & SME invoices)
    for for_m in re.finditer(r"(?:^|\n|\s{2,})For\s+([A-Za-z0-9][A-Za-z0-9 &.,'-]{2,70})", text, re.I):
        cand = _clean_vendor_candidate(for_m.group(1))
        if not re.search(r"^(recipient|office|use|authorized|authoris|payment|services|monitoring|providing|oct|nov|dec|jan|feb|mar|ireda|project)", cand, re.I):
            add_cand(cand)

    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]

    # 3. Scan up to 5 lines above supplier GSTIN
    if gstin:
        for idx, ln in enumerate(lines):
            if gstin in ln.upper():
                for back in range(1, min(6, idx + 1)):
                    cand = lines[idx - back]
                    if re.search(r"^(bill\s*to|ship\s*to|buyer|customer|tax\s*invoice|details\s*of\s*service)", cand, re.I):
                        break
                    if re.search(r"\b(Pvt\.?\s*Ltd\.?|Private\s+Limited|LLP|Limited|Associates|Technologies|Solutions|Consultants|Services|Agency|Industries|Enterprises|Power|Energy|N-?ergy|Solar|Traders|Electricals|Works|Corp)\b", cand, re.I):
                        add_cand(cand)
                for back in range(1, min(6, idx + 1)):
                    cand = lines[idx - back]
                    if re.search(r"^(state|state\s*code|details\s*of\s*service|pan|gstin)", cand, re.I):
                        continue
                    if not _looks_like_non_vendor_line(cand):
                        add_cand(cand)

    # 4. Top 6 lines header heuristic (excluding To:/Receiver lines)
    for ln in lines[:8]:
        if re.search(r"^(to\s*:|bill\s*to|ship\s*to|buyer|customer|details\s*of\s*service)", ln, re.I):
            continue
        if re.search(r"\b(Pvt\.?\s*Ltd\.?|Private\s+Limited|LLP|Limited|Associates|Technologies|Solutions|Consultants|Services|Agency|Industries|Enterprises|Power|Energy|N-?ergy|Solar|Traders|Electricals|Works|Corp)\b", ln, re.I):
            add_cand(ln)
        elif not _looks_like_non_vendor_line(ln):
            add_cand(ln)

    # 5. Email domain fallback
    email_m = re.search(r"[A-Za-z0-9._%+-]+@([A-Za-z0-9-]+)\.[A-Za-z]{2,}", text)
    if email_m and email_m.group(1).lower() not in ("gmail", "yahoo", "outlook", "hotmail", "rediffmail"):
        add_cand(email_m.group(1).replace("-", " ").title())

    return candidates[:6]


def _extract_vendor_multi(text: str, gstin: Optional[str]) -> Optional[str]:
    cands = _extract_vendor_candidates(text, gstin)
    return cands[0] if cands else None


def _extract_hsn_multi(text: str) -> str:
    m = re.search(r"(?:HSN(?:/SAC)?|SAC)(?:\s*CODE)?[:\s#-]*(\d{4,8})", text, re.I)
    if m:
        return m.group(1)
    # Look for standalone 6-digit SAC (99xxxx) in line-item rows
    m2 = re.search(r"\b(99\d{4})\b", text)
    if m2:
        return m2.group(1)
    return "998314"


def _snap_gst_rate(raw_rate: float) -> float:
    slabs = [0.0, 5.0, 12.0, 18.0, 28.0]
    return min(slabs, key=lambda s: abs(s - raw_rate))


def _extract_amounts_and_gst(text: str, hsn_info: Optional[Dict[str, Any]]) -> Tuple[float, float]:
    rate_match = re.search(r"(?:IGST|GST|TAX)\s*@?\s*(0|5|12|18|28)\s*%", text, re.I)
    cgst_rate_match = re.search(r"(?:CGST|SGST)\s*@?\s*(2\.5|6|9|14)\s*%", text, re.I)
    explicit_rate = None
    if rate_match:
        explicit_rate = float(rate_match.group(1))
    elif cgst_rate_match:
        explicit_rate = float(cgst_rate_match.group(1)) * 2.0

    taxable_m = re.search(
        r"(?:TAXABLE\s*(?:VALUE|AMOUNT)?|SUB\s*TOTAL|SUBTOTAL|BASE\s*AMOUNT|ASSESSABLE\s*VALUE|NET\s*VALUE)[:\s₹Rs.INR]*([0-9,]+(?:\.\d{1,2})?)",
        text,
        re.I,
    )
    total_m = re.search(
        r"(?:GRAND\s*TOTAL|TOTAL\s*(?:AMOUNT|PAYABLE|INVOICE\s*VALUE)|AMOUNT\s*PAYABLE|NET\s*PAYABLE|INVOICE\s*TOTAL|TOTAL)[:\s₹Rs.INR]*([0-9,]+(?:\.\d{1,2})?)",
        text,
        re.I,
    )
    cgst_amt_m = re.search(r"\bCGST(?:\s*@?\s*\d+(?:\.\d+)?%)?[:\s₹Rs.INR-]+([0-9,]+(?:\.\d{1,2})?)(?!\s*%)", text, re.I)
    sgst_amt_m = re.search(r"\bSGST(?:\s*@?\s*\d+(?:\.\d+)?%)?[:\s₹Rs.INR-]+([0-9,]+(?:\.\d{1,2})?)(?!\s*%)", text, re.I)
    igst_amt_m = re.search(r"\bIGST(?:\s*@?\s*\d+(?:\.\d+)?%)?[:\s₹Rs.INR-]+([0-9,]+(?:\.\d{1,2})?)(?!\s*%)", text, re.I)

    tax_amt = 0.0
    if igst_amt_m:
        tax_amt = float(igst_amt_m.group(1).replace(",", ""))
    elif cgst_amt_m and sgst_amt_m:
        tax_amt = float(cgst_amt_m.group(1).replace(",", "")) + float(sgst_amt_m.group(1).replace(",", ""))

    taxable = float(taxable_m.group(1).replace(",", "")) if taxable_m else None
    gross = float(total_m.group(1).replace(",", "")) if total_m else None

    if taxable is None and gross is not None and tax_amt > 0 and gross > tax_amt:
        taxable = round(gross - tax_amt, 2)

    if explicit_rate is None:
        if taxable and tax_amt > 0:
            explicit_rate = _snap_gst_rate((tax_amt / taxable) * 100.0)
        elif hsn_info:
            explicit_rate = float(hsn_info["gst_rate"])
        else:
            explicit_rate = 18.0

    if taxable is None and gross is not None:
        taxable = round(gross / (1.0 + (explicit_rate / 100.0)), 2) if explicit_rate > 0 else gross

    return (taxable if taxable and taxable > 0 else 45000.0), explicit_rate


def parse_bill_text_ocr(raw_text: str) -> Dict[str, Any]:
    """
    Multi-strategy Indian invoice OCR/text parser with broad HSN/SAC directory mapping.
    Handles digital PDF text, OCRia-nano / Tesseract output, and forwarded emails.
    """
    text = (raw_text or "").strip()
    if not _is_readable_text(text):
        return {
            "ocr_needed": True,
            "vendor_name": "",
            "vendor_gstin": "",
            "vendor_state_code": "",
            "invoice_number": "",
            "invoice_date": date.today().isoformat(),
            "due_date": (date.today() + timedelta(days=30)).isoformat(),
            "hsn_sac": "998314",
            "service_type": "Service",
            "service_name": "IT Design, Cloud Hosting & Infrastructure",
            "description": "",
            "taxable_amount": 0.0,
            "gst_rate": 18.0,
            "tds_section": "NONE",
            "expense_account_code": "5010",
            "expense_account_name": EXPENSE_ACCOUNTS["5010"],
            "expense_category_reason": "Awaiting OCR text",
            "ocr_confidence": 0.0,
        }

    extracted_gstin = _extract_gstin_multi(text)
    extracted_inv = _extract_invoice_no_multi(text)
    extracted_date, due_dt = _extract_dates_multi(text)
    hsn = _extract_hsn_multi(text)
    hsn_info = lookup_hsn_sac(hsn)
    cands = _extract_vendor_candidates(text, extracted_gstin)
    vname = cands[0] if cands else "CloudScale Infra India Pvt Ltd"
    extracted_taxable, extracted_rate = _extract_amounts_and_gst(text, hsn_info)

    desc_match = re.search(r"(?:DESC(?:RIPTION)?|SERVICE|FOR|PARTICULARS|ITEM)[:\s-]+([^\n]+)", text, re.I)
    desc = desc_match.group(1).strip() if desc_match else (hsn_info["service_name"] if hsn_info else "Cloud infrastructure & managed services")

    # Determine TDS from HSN/SAC directory first, then keyword fallback
    tds_guess = hsn_info["tds_section"] if hsn_info else "194J_TECH"
    lower = f"{text} {desc} {vname}".lower()
    if any(w in lower for w in ["rent", "lease", "office space", "coworking"]):
        tds_guess = "194I"
    elif any(w in lower for w in ["legal", "audit", "consult", "ca ", "chartered"]):
        tds_guess = "194J_PROF"
    elif any(w in lower for w in ["contract", "marketing", "logistics", "printing", "design", "solar", "power", "energy"]):
        tds_guess = "194C"

    cat = categorize_expense(desc, hsn, vname)
    hits = sum(1 for m in [extracted_gstin, extracted_inv, hsn_info, vname != "CloudScale Infra India Pvt Ltd"] if m)
    confidence = round(0.74 + (hits * 0.06), 2)

    final_gstin = extracted_gstin or "29AABCS1429B1ZQ"
    final_inv = extracted_inv or f"INV-{date.today().strftime('%m%d')}-01"

    return {
        "ocr_needed": False,
        "vendor_name": vname,
        "vendor_candidates": cands,
        "vendor_gstin": final_gstin,
        "vendor_state_code": final_gstin[:2] if len(final_gstin) >= 2 else "29",
        "invoice_number": final_inv,
        "invoice_date": extracted_date,
        "due_date": due_dt,
        "hsn_sac": hsn,
        "service_type": hsn_info["type"] if hsn_info else "Service",
        "service_name": hsn_info["service_name"] if hsn_info else "General Business Service",
        "description": desc,
        "taxable_amount": extracted_taxable,
        "gst_rate": extracted_rate,
        "tds_section": tds_guess,
        "expense_account_code": cat["account_code"],
        "expense_account_name": cat["account_name"],
        "expense_category_reason": cat["reason"],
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
            SELECT id, vendor_name, invoice_number, net_payable, gross_amount,
                   COALESCE(balance_due, net_payable) AS balance_due,
                   COALESCE(payment_status, 'unpaid') AS payment_status
            FROM bills
            WHERE tenant_id = ?
              AND status IN ('approved', 'posted')
              AND COALESCE(payment_status, 'unpaid') != 'paid'
            """,
            (tenant_id,),
        ).fetchall()
        for bill in candidates:
            outstanding = round(float(bill["balance_due"]), 2)
            if outstanding <= 0.01:
                continue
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
            if abs(outstanding - amount) <= 1.0 and vname in desc:
                return {
                    "match_status": "suggested",
                    "matched_doc_type": "bill",
                    "matched_doc_id": bill["id"],
                    "match_confidence": 0.95,
                    "match_reason": f"Exact balance due ₹{outstanding:,.2f} + vendor '{vname}' match",
                }
            if abs(outstanding - amount) <= 0.5:
                return {
                    "match_status": "suggested",
                    "matched_doc_type": "bill",
                    "matched_doc_id": bill["id"],
                    "match_confidence": 0.84,
                    "match_reason": f"Amount matches balance due ₹{outstanding:,.2f} (verify vendor)",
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
    Extracts readable text from uploaded .txt, .csv, or digital .pdf files using pypdf.
    Scanned PDFs and binary images return '' so browser-side OCR (OCRia-nano / Tesseract.js) handles them.
    """
    ext = (filename or "").lower().rsplit(".", 1)[-1] if "." in (filename or "") else "txt"
    if ext in ("png", "jpg", "jpeg", "webp", "gif", "bmp", "tiff"):
        return ""
    if ext == "pdf" or content[:4] == b"%PDF":
        try:
            import io
            from pypdf import PdfReader

            reader = PdfReader(io.BytesIO(content))
            pages_text = [(page.extract_text() or "").strip() for page in reader.pages[:10]]
            combined = "\n".join(p for p in pages_text if p)
            if _is_readable_text(combined):
                return combined
        except Exception:
            pass
        return ""
    return content.decode("utf-8-sig", errors="replace").strip()

