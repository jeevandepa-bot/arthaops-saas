"""
CA Export generators:
- TallyPrime-compatible XML voucher import envelope
- GSTR / Purchase Register CSV
- TDS Payable Summary CSV
- MCA Edit Log (Rule 3(1)) Audit Trail CSV
"""

import csv
import io
from typing import Optional
try:
    import pysqlite3.dbapi2 as sqlite3
except ImportError:
    import sqlite3
from xml.sax.saxutils import escape


VALID_TALLY_VOUCHER_TYPES = {"PURCHASE", "SALES", "PAYMENT", "RECEIPT", "JOURNAL", "REVERSAL"}


def generate_tally_xml(conn: sqlite3.Connection, tenant_id: str, voucher_type: Optional[str] = None) -> str:
    tenant = conn.execute("SELECT name FROM tenants WHERE id = ?", (tenant_id,)).fetchone()
    company_name = escape(tenant["name"] if tenant else "ArthaOps Client")

    if voucher_type:
        vt = voucher_type.strip().upper()
        if vt not in VALID_TALLY_VOUCHER_TYPES:
            raise ValueError(f"Unsupported voucher_type '{voucher_type}'. Allowed: {', '.join(sorted(VALID_TALLY_VOUCHER_TYPES))}.")
        vouchers = conn.execute(
            "SELECT * FROM vouchers WHERE tenant_id = ? AND voucher_type = ? ORDER BY posting_date ASC, created_at ASC",
            (tenant_id, vt),
        ).fetchall()
    else:
        vouchers = conn.execute(
            "SELECT * FROM vouchers WHERE tenant_id = ? ORDER BY posting_date ASC, created_at ASC",
            (tenant_id,),
        ).fetchall()

    messages = []
    for v in vouchers:
        entries = conn.execute(
            "SELECT * FROM ledger_entries WHERE voucher_id = ? ORDER BY debit DESC",
            (v["id"],),
        ).fetchall()
        tally_date = v["posting_date"].replace("-", "")
        vtype_map = {
            "PURCHASE": "Purchase",
            "SALES": "Sales",
            "PAYMENT": "Payment",
            "RECEIPT": "Receipt",
            "JOURNAL": "Journal",
            "REVERSAL": "Journal",
        }
        tv_type = vtype_map.get(v["voucher_type"], "Journal")
        party_name = ""
        for le in entries:
            if le["party_name"]:
                party_name = le["party_name"]
                break
        guid = f"ARTHAOPS-{tenant_id}-{v['id']}"
        remote_id = v["idempotency_key"] or guid
        party_tag = f"\n          <PARTYLEDGERNAME>{escape(party_name)}</PARTYLEDGERNAME>" if party_name else ""
        lines_xml = []
        for le in entries:
            amt = -round(float(le["debit"]), 2) if float(le["debit"]) > 0 else round(float(le["credit"]), 2)
            is_deemed_pos = "Yes" if float(le["debit"]) > 0 else "No"
            lines_xml.append(
                f"""          <ALLLEDGERENTRIES.LIST>
            <LEDGERNAME>{escape(le['account_name'])}</LEDGERNAME>
            <ISDEEMEDPOSITIVE>{is_deemed_pos}</ISDEEMEDPOSITIVE>
            <AMOUNT>{amt:.2f}</AMOUNT>
          </ALLLEDGERENTRIES.LIST>"""
            )
        messages.append(
            f"""      <TALLYMESSAGE xmlns:UDF="TallyUDF">
        <VOUCHER VCHTYPE="{tv_type}" ACTION="Create">
          <GUID>{escape(guid)}</GUID>
          <REMOTEID>{escape(remote_id)}</REMOTEID>
          <DATE>{tally_date}</DATE>
          <EFFECTIVEDATE>{tally_date}</EFFECTIVEDATE>
          <VOUCHERTYPENAME>{tv_type}</VOUCHERTYPENAME>
          <VOUCHERNUMBER>{escape(v['voucher_number'])}</VOUCHERNUMBER>{party_tag}
          <NARRATION>{escape(v['narration'])}</NARRATION>
{chr(10).join(lines_xml)}
        </VOUCHER>
      </TALLYMESSAGE>"""
        )

    return f"""<?xml version="1.0" encoding="UTF-8"?>
<ENVELOPE>
  <HEADER>
    <TALLYREQUEST>Import Data</TALLYREQUEST>
  </HEADER>
  <BODY>
    <IMPORTDATA>
      <REQUESTDESC>
        <REPORTNAME>Vouchers</REPORTNAME>
        <STATICVARIABLES>
          <SVCURRENTCOMPANY>{company_name}</SVCURRENTCOMPANY>
        </STATICVARIABLES>
      </REQUESTDESC>
      <REQUESTDATA>
{chr(10).join(messages)}
      </REQUESTDATA>
    </IMPORTDATA>
  </BODY>
</ENVELOPE>
"""


def generate_purchase_register_csv(conn: sqlite3.Connection, tenant_id: str) -> str:
    rows = conn.execute(
        """
        SELECT invoice_date, invoice_number, vendor_name, vendor_gstin, hsn_sac,
               taxable_amount, gst_rate, cgst_amount, sgst_amount, igst_amount,
               gross_amount, tds_section, tds_amount, net_payable, status, voucher_id
        FROM bills WHERE tenant_id = ? ORDER BY invoice_date DESC
        """,
        (tenant_id,),
    ).fetchall()
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "Invoice Date", "Invoice No", "Vendor Name", "Vendor GSTIN", "HSN/SAC",
        "Taxable Value", "GST Rate %", "CGST", "SGST", "IGST",
        "Gross Amount", "TDS Section", "TDS Amount", "Net Payable", "Status", "Voucher ID"
    ])
    for r in rows:
        writer.writerow(list(r))
    return buf.getvalue()


def generate_tds_csv(conn: sqlite3.Connection, tenant_id: str) -> str:
    rows = conn.execute(
        """
        SELECT invoice_date, invoice_number, vendor_name, vendor_gstin,
               taxable_amount, tds_section, tds_rate, tds_amount, status
        FROM bills
        WHERE tenant_id = ? AND tds_amount > 0 AND status != 'rejected'
        ORDER BY tds_section ASC, invoice_date DESC
        """,
        (tenant_id,),
    ).fetchall()
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "Invoice Date", "Invoice No", "Vendor Name", "Vendor GSTIN",
        "Taxable Base", "TDS Section", "TDS Rate %", "TDS Deducted", "Status"
    ])
    for r in rows:
        writer.writerow(list(r))
    return buf.getvalue()


def generate_audit_log_csv(conn: sqlite3.Connection, tenant_id: str) -> str:
    rows = conn.execute(
        """
        SELECT created_at, entity_type, entity_id, action, actor, actor_role, rule_version, diff_json
        FROM audit_log WHERE tenant_id = ? ORDER BY created_at DESC
        """,
        (tenant_id,),
    ).fetchall()
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "Timestamp (UTC)", "Entity Type", "Entity ID", "Action", "Actor", "Role", "Rule Version", "Details JSON"
    ])
    for r in rows:
        writer.writerow(list(r))
    return buf.getvalue()


VALID_BANK_FORMATS = {"GENERIC_CSV", "HDFC_ENET", "ICICI_CIB", "SBI_CMP"}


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


def generate_payout_batch_csv(
    conn: sqlite3.Connection,
    tenant_id: str,
    batch_id: str,
    bank_format: str = "GENERIC_CSV",
) -> str:
    fmt = (bank_format or "GENERIC_CSV").strip().upper()
    if fmt not in VALID_BANK_FORMATS:
        raise ValueError(f"Unsupported bank_format '{bank_format}'. Allowed: {', '.join(sorted(VALID_BANK_FORMATS))}.")

    batch = conn.execute(
        "SELECT * FROM payment_batches WHERE id = ? AND tenant_id = ?",
        (batch_id, tenant_id),
    ).fetchone()
    if not batch:
        raise ValueError(f"Payment batch '{batch_id}' not found.")

    items = conn.execute(
        """
        SELECT pbi.*, v.name AS vendor_name, v.gstin AS vendor_gstin,
               v.bank_account_masked, v.bank_ifsc, v.upi_vpa,
               b.invoice_number
        FROM payment_batch_items pbi
        JOIN vendors v ON v.id = pbi.vendor_id
        JOIN bills b ON b.id = pbi.bill_id
        WHERE pbi.batch_id = ? AND pbi.tenant_id = ?
        ORDER BY pbi.created_at ASC
        """,
        (batch_id, tenant_id),
    ).fetchall()

    buf = io.StringIO()
    writer = csv.writer(buf)

    if fmt == "HDFC_ENET":
        writer.writerow([
            "Transaction Type", "Beneficiary Code", "Beneficiary Name",
            "Beneficiary Account No", "IFSC Code", "Amount",
            "Payment Mode", "Value Date", "Customer Reference No", "Narration",
        ])
        for it in items:
            tx_type = "R" if it["payment_mode"] == "RTGS" else ("I" if it["payment_mode"] == "IMPS" else "N")
            writer.writerow([
                tx_type,
                it["vendor_id"],
                it["vendor_name"],
                it["bank_account_masked"] or "",
                it["bank_ifsc"] or "",
                f"{float(it['amount']):.2f}",
                it["payment_mode"],
                batch["scheduled_date"],
                f"{batch['batch_number']}-{it['id'][-6:]}",
                f"Payment for {it['invoice_number']}",
            ])
    elif fmt == "ICICI_CIB":
        writer.writerow([
            "Debit Account", "Beneficiary Name", "Beneficiary Account",
            "IFSC", "Amount", "Payment Type", "Remarks", "Invoice Ref",
        ])
        for it in items:
            writer.writerow([
                batch["bank_account_code"],
                it["vendor_name"],
                it["bank_account_masked"] or "",
                it["bank_ifsc"] or "",
                f"{float(it['amount']):.2f}",
                it["payment_mode"],
                f"{batch['batch_number']} {it['vendor_name']}",
                it["invoice_number"],
            ])
    elif fmt == "SBI_CMP":
        writer.writerow([
            "Beneficiary Name", "Account No", "IFSC", "Amount",
            "Mode", "Payment Ref", "Invoice No", "Scheduled Date",
        ])
        for it in items:
            writer.writerow([
                it["vendor_name"],
                it["bank_account_masked"] or "",
                it["bank_ifsc"] or "",
                f"{float(it['amount']):.2f}",
                it["payment_mode"],
                f"{batch['batch_number']}/{it['id'][-6:]}",
                it["invoice_number"],
                batch["scheduled_date"],
            ])
    else:  # GENERIC_CSV
        writer.writerow([
            "Batch Number", "Item ID", "Vendor Name", "Vendor GSTIN",
            "Account Number", "IFSC", "UPI VPA", "Bill No",
            "Amount", "Payment Mode", "Scheduled Date", "Status", "UTR",
        ])
        for it in items:
            writer.writerow([
                batch["batch_number"],
                it["id"],
                it["vendor_name"],
                it["vendor_gstin"],
                it["bank_account_masked"] or "",
                it["bank_ifsc"] or "",
                it["upi_vpa"] or "",
                it["invoice_number"],
                f"{float(it['amount']):.2f}",
                it["payment_mode"],
                batch["scheduled_date"],
                it["status"],
                it["utr_ref"] or "",
            ])

    return buf.getvalue()


def generate_tds_26q_csv(
    conn: sqlite3.Connection,
    tenant_id: str,
    fy: Optional[str] = None,
    quarter: Optional[str] = None,
) -> str:
    rows = conn.execute(
        """
        SELECT b.id, b.invoice_date, b.invoice_number, b.vendor_name, b.vendor_gstin,
               b.taxable_amount, b.tds_section, b.tds_rate, b.tds_amount, b.status,
               COALESCE(v.pan, SUBSTR(b.vendor_gstin, 3, 10)) AS deductee_pan,
               COALESCE(v.pan_status, 'valid') AS pan_status
        FROM bills b
        LEFT JOIN vendors v
          ON v.tenant_id = b.tenant_id
         AND (v.id = b.vendor_id OR UPPER(v.gstin) = UPPER(b.vendor_gstin))
        WHERE b.tenant_id = ? AND b.tds_amount > 0 AND b.status != 'rejected'
        ORDER BY b.invoice_date DESC, b.tds_section ASC
        """,
        (tenant_id,),
    ).fetchall()

    challans = conn.execute(
        """
        SELECT tds_section, fy, quarter, tax_period, bsr_code, challan_serial_no, deposit_date
        FROM tds_challans
        WHERE tenant_id = ?
        ORDER BY deposit_date DESC, created_at DESC
        """,
        (tenant_id,),
    ).fetchall()

    challan_by_q: dict[tuple[str, str, str], sqlite3.Row] = {}
    challan_by_tp: dict[tuple[str, str], sqlite3.Row] = {}
    for ch in challans:
        qk = (ch["tds_section"], ch["fy"], ch["quarter"])
        if qk not in challan_by_q:
            challan_by_q[qk] = ch
        tk = (ch["tds_section"], ch["tax_period"])
        if tk not in challan_by_tp:
            challan_by_tp[tk] = ch

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "FY", "Quarter", "Tax Period", "Invoice Date", "Invoice No",
        "Vendor Name", "Vendor GSTIN", "Deductee PAN", "PAN Status",
        "206AA Applied", "TDS Section", "Taxable Base", "TDS Rate %",
        "TDS Deducted", "Bill Status", "Challan BSR Code",
        "Challan Serial No", "Challan Deposit Date", "Ready For 26Q",
    ])

    fy_filter = fy.strip() if fy else None
    q_filter = quarter.strip().upper() if quarter else None

    for r in rows:
        b_fy, b_q, b_tp = _fy_quarter_from_date(r["invoice_date"])
        if fy_filter and b_fy != fy_filter:
            continue
        if q_filter and b_q != q_filter:
            continue

        pan_status = (r["pan_status"] or "valid").lower()
        sec_206aa = "Y" if pan_status in ("missing", "inoperative") else "N"
        ch = challan_by_q.get((r["tds_section"], b_fy, b_q)) or challan_by_tp.get((r["tds_section"], b_tp))
        bsr = ch["bsr_code"] if ch else ""
        serial = ch["challan_serial_no"] if ch else ""
        dep_date = ch["deposit_date"] if ch else ""

        if pan_status in ("missing", "inoperative"):
            readiness = "206AA_PAN_ISSUE"
        elif r["status"] not in ("posted", "paid"):
            readiness = "BILL_UNPOSTED"
        elif not ch:
            readiness = "CHALLAN_PENDING"
        else:
            readiness = "READY"

        writer.writerow([
            b_fy,
            b_q,
            b_tp,
            r["invoice_date"],
            r["invoice_number"],
            r["vendor_name"],
            r["vendor_gstin"],
            r["deductee_pan"] or "",
            pan_status,
            sec_206aa,
            r["tds_section"],
            f"{float(r['taxable_amount']):.2f}",
            f"{float(r['tds_rate']):.2f}",
            f"{float(r['tds_amount']):.2f}",
            r["status"],
            bsr,
            serial,
            dep_date,
            readiness,
        ])

    return buf.getvalue()

