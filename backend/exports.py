"""
CA Export generators:
- TallyPrime-compatible XML voucher import envelope
- GSTR / Purchase Register CSV
- TDS Payable Summary CSV
- MCA Edit Log (Rule 3(1)) Audit Trail CSV
"""

import csv
import io
try:
    import pysqlite3.dbapi2 as sqlite3
except ImportError:
    import sqlite3
from xml.sax.saxutils import escape


def generate_tally_xml(conn: sqlite3.Connection, tenant_id: str) -> str:
    tenant = conn.execute("SELECT name FROM tenants WHERE id = ?", (tenant_id,)).fetchone()
    company_name = escape(tenant["name"] if tenant else "ArthaOps Client")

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
