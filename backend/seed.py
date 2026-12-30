"""
Seed realistic multi-tenant Indian B2B service firm data for ArthaOps.
Idempotent: skips seeding if tenants already exist.
"""

import json
from datetime import date, timedelta

from .db import (
    INTEGRATION_CATALOG,
    RULE_VERSION,
    backfill_bill_balances,
    db_tx,
    init_db,
    new_id,
    post_balanced_voucher,
    utc_now,
    write_audit,
)
from .rules import (
    check_bill_exceptions,
    compute_gst_split,
    compute_msme_due_date,
    compute_tds,
    match_bank_transaction,
)

STANDARD_COA = [
    ("1010", "HDFC Current A/c - 4821", "Asset"),
    ("1100", "Accounts Receivable", "Asset"),
    ("1150", "Vendor Advances", "Asset"),
    ("1210", "Input CGST", "Asset"),
    ("1220", "Input SGST", "Asset"),
    ("1230", "Input IGST", "Asset"),
    ("2010", "Accounts Payable", "Liability"),
    ("2110", "Output CGST", "Liability"),
    ("2120", "Output SGST", "Liability"),
    ("2130", "Output IGST", "Liability"),
    ("2200", "TDS Payable", "Liability"),
    ("2300", "Salaries & PF/ESI Payable", "Liability"),
    ("3000", "Owner Equity & Retained Earnings", "Equity"),
    ("4010", "Consulting & Service Revenue", "Income"),
    ("5010", "Cloud & Software Expenses", "Expense"),
    ("5020", "Professional & Legal Fees", "Expense"),
    ("5030", "Office Rent", "Expense"),
    ("5040", "Marketing & Contractor Expenses", "Expense"),
    ("5050", "Bank Charges", "Expense"),
]

STARTER_COMPLIANCE_TASKS = [
    ("TDS Deposit (194C / 194J / 194I)", "TDS", "2026-12", "2027-01-07", "ready", 0.0, "Accountant"),
    ("GSTR-1 Outward Supplies", "GST", "2026-12", "2027-01-11", "ready", 0.0, "CA"),
    ("GST IMS Review & Recomputation", "GST", "2026-12", "2027-01-14", "attention", 0.0, "CA"),
    ("PF ECR & ESIC Contribution Export", "PF/ESI", "2026-12", "2027-01-15", "in_progress", 0.0, "HR / Accountant"),
    ("GSTR-3B Summary Filing & Set-off", "GST", "2026-12", "2027-01-20", "in_progress", 0.0, "CA"),
    ("MCA Rule 3(1) Edit Log Verification", "MCA", "FY 26-27", "2027-01-31", "filed", 0.0, "CA"),
]


def initialize_tenant_defaults(conn, tenant_id: str, include_tasks: bool = True) -> None:
    """Initializes standard Indian COA, starter compliance tasks, and default integration rows for a tenant."""
    now = utc_now()
    for code, acc_name, acc_type in STANDARD_COA:
        conn.execute(
            """
            INSERT OR IGNORE INTO accounts (id, tenant_id, code, name, type, is_system)
            VALUES (?, ?, ?, ?, ?, 1)
            """,
            (new_id("acc"), tenant_id, code, acc_name, acc_type),
        )
    if include_tasks:
        for title, cat, period, due, status, liab, role in STARTER_COMPLIANCE_TASKS:
            conn.execute(
                """
                INSERT INTO compliance_tasks (id, tenant_id, title, category, tax_period, due_date, status, estimated_liability, owner_role, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (new_id("cmp"), tenant_id, title, cat, period, due, status, liab, role, now),
            )
    for item in INTEGRATION_CATALOG:
        conn.execute(
            """
            INSERT OR IGNORE INTO integrations (
                id, tenant_id, provider_key, display_name, status, environment,
                endpoint_url, account_identifier, secret_hint, secret_sha256, config_json, updated_at
            ) VALUES (?, ?, ?, ?, 'disconnected', 'sandbox', ?, NULL, NULL, NULL, '{}', ?)
            """,
            (new_id("int"), tenant_id, item["provider_key"], item["display_name"], item["default_endpoint"], now),
        )


def _seed_tenant_data(conn, tenant_id, name, gstin, pan, state_code, state_name, fee):
    now = utc_now()
    conn.execute(
        """
        INSERT INTO tenants (id, name, gstin, pan, state_code, state_name, monthly_fee_inr, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (tenant_id, name, gstin, pan, state_code, state_name, fee, now),
    )

    initialize_tenant_defaults(conn, tenant_id, include_tasks=False)

    # Opening bank & equity balance voucher (strictly balanced)
    post_balanced_voucher(
        conn,
        tenant_id=tenant_id,
        voucher_type="JOURNAL",
        posting_date="2026-12-01",
        narration="Opening bank balance brought forward for December 2026",
        entries=[
            {"account_code": "1010", "account_name": "HDFC Current A/c - 4821", "debit": 1485000.0, "credit": 0},
            {"account_code": "3000", "account_name": "Owner Equity & Retained Earnings", "debit": 0, "credit": 1485000.0},
        ],
        idempotency_key=f"open-bal-{tenant_id}",
        created_by="CA Onboarding",
        actor_role="CA",
    )

    # Vendors (all GSTINs carry valid mod-36 check characters)
    vendors_data = [
        {
            "name": "CloudScale Infra India Pvt Ltd",
            "gstin": "29AABCC1234D1Z7",
            "pan": "AABCC1234D",
            "state_code": "29",
            "tds_section": "194J_TECH",
            "bank_account_masked": "XXXX-XXXX-8912",
            "bank_ifsc": "HDFC0001245",
            "verified": 1,
            "fy_paid_cumulative": 240000,
            "msme_udyam_number": "UDYAM-KA-01-0041298",
            "msme_category": "Small",
            "msme_activity": "Services",
            "msme_credit_days": 30,
            "pan_status": "valid",
            "upi_vpa": "cloudscale@hdfcbank",
            "vendor_email": "billing@cloudscaleinfra.in",
            "vendor_phone": "+91-8041229900",
        },
        {
            "name": "Desai & Rao Chartered Accountants",
            "gstin": "27AAFFD5678E1ZA",
            "pan": "AAFFD5678E",
            "state_code": "27",
            "tds_section": "194J_PROF",
            "bank_account_masked": "XXXX-XXXX-3310",
            "bank_ifsc": "ICIC0000412",
            "verified": 1,
            "fy_paid_cumulative": 180000,
            "msme_udyam_number": "UDYAM-MH-19-0082314",
            "msme_category": "Micro",
            "msme_activity": "Services",
            "msme_credit_days": 15,
            "pan_status": "valid",
            "upi_vpa": "desairao@icici",
            "vendor_email": "accounts@desairao.in",
            "vendor_phone": "+91-2240118822",
        },
        {
            "name": "WeWork Space India Pvt Ltd",
            "gstin": "29AABCW9012F1ZB",
            "pan": "AABCW9012F",
            "state_code": "29",
            "tds_section": "194I",
            "bank_account_masked": "XXXX-XXXX-7721",
            "bank_ifsc": "KKBK0000431",
            "verified": 1,
            "fy_paid_cumulative": 720000,
            "msme_udyam_number": None,
            "msme_category": "None",
            "msme_activity": None,
            "msme_credit_days": 30,
            "pan_status": "valid",
            "upi_vpa": None,
            "vendor_email": "ar-india@wework.example.in",
            "vendor_phone": "+91-8067113300",
        },
        {
            "name": "PixelCraft Digital Agency LLP",
            "gstin": "27AABCP3456G1ZG",
            "pan": "AABCP3456G",
            "state_code": "27",
            "tds_section": "194C",
            "bank_account_masked": "XXXX-XXXX-9988",
            "bank_ifsc": "UTIB0000921",
            "verified": 0,
            "fy_paid_cumulative": 95000,
            "msme_udyam_number": "UDYAM-MH-18-0115672",
            "msme_category": "Micro",
            "msme_activity": "Services",
            "msme_credit_days": 15,
            "pan_status": "valid",
            "upi_vpa": "pixelcraft@okaxis",
            "vendor_email": "finance@pixelcraft.in",
            "vendor_phone": "+91-2266554433",
        },
    ]
    vendor_ids = {}
    for v in vendors_data:
        vid = new_id("vnd")
        vendor_ids[v["name"]] = vid
        conn.execute(
            """
            INSERT INTO vendors (
                id, tenant_id, name, gstin, pan, state_code, default_tds_section,
                bank_account_masked, bank_ifsc, beneficiary_verified, beneficiary_changed_at,
                fy_paid_cumulative, msme_udyam_number, msme_category, msme_activity,
                msme_credit_days, pan_status, upi_vpa, vendor_email, vendor_phone, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                vid, tenant_id, v["name"], v["gstin"], v["pan"], v["state_code"], v["tds_section"],
                v["bank_account_masked"], v["bank_ifsc"], v["verified"],
                None if v["verified"] else "2026-12-26T10:15:00Z", v["fy_paid_cumulative"],
                v["msme_udyam_number"], v["msme_category"], v["msme_activity"],
                v["msme_credit_days"], v["pan_status"], v["upi_vpa"],
                v["vendor_email"], v["vendor_phone"], now,
            ),
        )

    # Customers (all GSTINs carry valid mod-36 check characters)
    customers_data = [
        ("FinEdge Analytics Pvt Ltd", "29AABCF4411K1ZO", "29", "finance@finedge.in", "+91-9845011223"),
        ("Bharat Logistics Corp", "27AABCB7722M1ZG", "27", "ap@bharatlogistics.in", "+91-9820033445"),
        ("Surya Healthcare Systems", "36AABCS8833N1ZS", "36", "accounts@suryahc.in", "+91-9701055667"),
    ]
    cust_ids = {}
    for cname, cgstin, cstate, email, phone in customers_data:
        cid = new_id("cust")
        cust_ids[cname] = cid
        conn.execute(
            """
            INSERT INTO customers (id, tenant_id, name, gstin, state_code, email, phone, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (cid, tenant_id, cname, cgstin, cstate, email, phone, now),
        )

    # Bills: mix of posted, approved, needs_review (exceptions), and draft
    bills_spec = [
        {
            "vendor": vendors_data[0],
            "inv_no": "CS-2026-1041",
            "inv_date": "2026-12-05",
            "due_date": "2027-01-04",
            "hsn": "998314",
            "desc": "Production cloud hosting & database cluster (Dec)",
            "taxable": 82000.0,
            "rate": 18.0,
            "tds": "194J_TECH",
            "status": "posted",
            "post_it": True,
            "reapprove": False,
        },
        {
            "vendor": vendors_data[2],
            "inv_no": "WW-BLR-8842",
            "inv_date": "2026-12-03",
            "due_date": "2026-12-31",
            "hsn": "997212",
            "desc": "Co-working office lease (18 seats, Dec 2026)",
            "taxable": 120000.0,
            "rate": 18.0,
            "tds": "194I",
            "status": "approved",
            "post_it": True,
            "reapprove": False,
        },
        {
            "vendor": vendors_data[1],
            "inv_no": "DR-CA-2612",
            "inv_date": "2026-12-18",
            "due_date": "2027-01-17",
            "hsn": "998222",
            "desc": "Monthly GST, TDS filing & advisory retainer",
            "taxable": 45000.0,
            "rate": 18.0,
            "tds": "194J_PROF",
            "status": "needs_review",
            "post_it": False,
            "reapprove": False,
        },
        {
            "vendor": vendors_data[3],
            "inv_no": "PC-MUM-509",
            "inv_date": "2026-12-26",
            "due_date": "2027-01-10",
            "hsn": "998361",
            "desc": "Performance marketing & landing page sprint",
            "taxable": 68000.0,
            "rate": 18.0,
            "tds": "194C",
            "status": "needs_review",
            "post_it": False,
            "reapprove": True,
        },
    ]

    created_bills = {}
    for spec in bills_spec:
        v = spec["vendor"]
        vname = v["name"]
        vgstin = v["gstin"]
        vstate = v["state_code"]
        cum = v["fy_paid_cumulative"]
        gst = compute_gst_split(spec["taxable"], spec["rate"], vstate, state_code)
        tds = compute_tds(spec["taxable"], spec["tds"], cum, v["pan_status"])
        net_payable = round(gst["gross_amount"] - tds["tds_amount"], 2)
        msme_due, _ = compute_msme_due_date(
            spec["inv_date"],
            v["msme_category"],
            v["msme_activity"] or "",
            v["msme_credit_days"],
        )
        bid = new_id("bill")
        exceptions = check_bill_exceptions(
            conn,
            tenant_id=tenant_id,
            vendor_gstin=vgstin,
            vendor_name=vname,
            invoice_number=spec["inv_no"],
            invoice_date=spec["inv_date"],
            hsn_sac=spec["hsn"],
            taxable_amount=spec["taxable"],
            gross_amount=gst["gross_amount"],
            tds_section=spec["tds"],
            beneficiary_reapproval_required=spec["reapprove"],
        )
        idem = f"bill-post-{tenant_id}-{spec['inv_no']}"
        voucher_id = None
        final_status = spec["status"]
        if spec["post_it"]:
            exp_code, exp_name = ("5010", "Cloud & Software Expenses") if "Cloud" in vname else ("5030", "Office Rent")
            entries = [{"account_code": exp_code, "account_name": exp_name, "debit": gst["taxable_amount"], "credit": 0, "party_name": vname}]
            if gst["cgst_amount"] > 0:
                entries.append({"account_code": "1210", "account_name": "Input CGST", "debit": gst["cgst_amount"], "credit": 0, "party_name": vname})
                entries.append({"account_code": "1220", "account_name": "Input SGST", "debit": gst["sgst_amount"], "credit": 0, "party_name": vname})
            if gst["igst_amount"] > 0:
                entries.append({"account_code": "1230", "account_name": "Input IGST", "debit": gst["igst_amount"], "credit": 0, "party_name": vname})
            entries.append({"account_code": "2010", "account_name": "Accounts Payable", "debit": 0, "credit": net_payable, "party_name": vname})
            if tds["tds_amount"] > 0:
                entries.append({"account_code": "2200", "account_name": "TDS Payable", "debit": 0, "credit": tds["tds_amount"], "party_name": vname})
            vch = post_balanced_voucher(
                conn,
                tenant_id=tenant_id,
                voucher_type="PURCHASE",
                posting_date=spec["inv_date"],
                narration=f"Purchase bill {spec['inv_no']} — {vname} (TDS {tds['tds_section']})",
                entries=entries,
                source_doc_type="bill",
                source_doc_id=bid,
                idempotency_key=idem,
                created_by="Priya Nair (Checker)",
                actor_role="Accountant",
            )
            voucher_id = vch["id"]

        conn.execute(
            """
            INSERT INTO bills (
                id, tenant_id, vendor_id, vendor_name, vendor_gstin, vendor_state_code,
                invoice_number, invoice_date, due_date, hsn_sac, description,
                taxable_amount, gst_rate, cgst_amount, sgst_amount, igst_amount, gross_amount,
                tds_section, tds_rate, tds_amount, net_payable,
                source_type, source_filename, ocr_confidence, status, exceptions_json,
                rule_version, maker_id, checker_id, voucher_id, idempotency_key,
                beneficiary_reapproval_required, amount_paid, credit_note_adjusted,
                advance_adjusted, balance_due, payment_status, acceptance_date,
                msme_due_date, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                bid, tenant_id, vendor_ids[vname], vname, vgstin, vstate,
                spec["inv_no"], spec["inv_date"], spec["due_date"], spec["hsn"], spec["desc"],
                gst["taxable_amount"], gst["gst_rate"], gst["cgst_amount"], gst["sgst_amount"], gst["igst_amount"], gst["gross_amount"],
                tds["tds_section"], tds["tds_rate"], tds["tds_amount"], net_payable,
                "email_ocr", f"{spec['inv_no']}.pdf", 0.96, final_status, json.dumps(exceptions),
                RULE_VERSION, "Rohan Mehta (Maker)", "Priya Nair (Checker)" if spec["post_it"] else None,
                voucher_id, idem if spec["post_it"] else None, 1 if spec["reapprove"] else 0,
                0.0, 0.0, 0.0, net_payable, "unpaid", spec["inv_date"], msme_due, now, now,
            ),
        )
        created_bills[spec["inv_no"]] = (bid, net_payable, vname)

    # Sales Invoices (AR)
    sales_spec = [
        (customers_data[0], "AR-2627-0112", "2026-12-04", "2026-12-19", "998313", "Data engineering retainer — Dec 2026", 320000.0, 18.0, "overdue", 0.0),
        (customers_data[1], "AR-2627-0113", "2026-12-10", "2027-01-09", "998314", "Cloud migration milestone 2", 450000.0, 18.0, "sent", 0.0),
        (customers_data[2], "AR-2627-0114", "2026-12-14", "2027-01-13", "998313", "ERP automation workshop & scoping", 180000.0, 18.0, "sent", 0.0),
    ]
    for cust, ino, idate, ddate, hsn, desc, taxable, rate, st, paid in sales_spec:
        cname, cgstin, cstate, _, _ = cust
        gst = compute_gst_split(taxable, rate, state_code, cstate)
        sid = new_id("si")
        irn = f"IRN26{tenant_id[-3:].upper()}{ino.replace('-', '')}9A8B7C"
        entries = [
            {"account_code": "1100", "account_name": "Accounts Receivable", "debit": gst["gross_amount"], "credit": 0, "party_name": cname},
            {"account_code": "4010", "account_name": "Consulting & Service Revenue", "debit": 0, "credit": gst["taxable_amount"], "party_name": cname},
        ]
        if gst["cgst_amount"] > 0:
            entries.append({"account_code": "2110", "account_name": "Output CGST", "debit": 0, "credit": gst["cgst_amount"], "party_name": cname})
            entries.append({"account_code": "2120", "account_name": "Output SGST", "debit": 0, "credit": gst["sgst_amount"], "party_name": cname})
        else:
            entries.append({"account_code": "2130", "account_name": "Output IGST", "debit": 0, "credit": gst["igst_amount"], "party_name": cname})

        vch = post_balanced_voucher(
            conn,
            tenant_id=tenant_id,
            voucher_type="SALES",
            posting_date=idate,
            narration=f"Sales invoice {ino} — {cname}",
            entries=entries,
            source_doc_type="sales_invoice",
            source_doc_id=sid,
            idempotency_key=f"si-post-{tenant_id}-{ino}",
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
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                sid, tenant_id, cust_ids[cname], cname, cgstin, cstate,
                ino, idate, ddate, hsn, desc,
                gst["taxable_amount"], gst["gst_rate"], gst["cgst_amount"], gst["sgst_amount"], gst["igst_amount"], gst["gross_amount"],
                irn, st, paid, vch["id"], now,
            ),
        )

    # Bank Transactions (mix ready for deterministic auto-matching)
    bank_rows = [
        ("2026-12-22", "UTR6356119801", "NEFT CR FINEDGE ANALYTICS AR-2627-0112", 377600.0, "CREDIT"),
        ("2026-12-24", "UTR6356119802", "IMPS DR CLOUDSCALE INFRA CS-2026-1041", round(created_bills["CS-2026-1041"][1], 2), "DEBIT"),
        ("2026-12-27", "UTR6356119803", "UPI CR BHARAT LOGISTICS PART PMT", 250000.0, "CREDIT"),
        ("2026-12-28", "UTR6356119804", "BANK CHG SMS & NEFT FEE DEC", 590.0, "DEBIT"),
    ]
    for bdate, utr, desc, amt, btype in bank_rows:
        m = match_bank_transaction(conn, tenant_id, {"txn_type": btype, "amount": amt, "description": desc, "utr_ref": utr})
        conn.execute(
            """
            INSERT INTO bank_transactions (
                id, tenant_id, txn_date, utr_ref, description, amount, txn_type,
                match_status, matched_doc_type, matched_doc_id, match_confidence, match_reason,
                settlement_voucher_id, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
            """,
            (
                new_id("btx"), tenant_id, bdate, utr, desc, amt, btype,
                m["match_status"], m["matched_doc_type"], m["matched_doc_id"], m["match_confidence"], m["match_reason"], now,
            ),
        )

    # GST IMS (Invoice Management System) items
    ims_rows = [
        ("CloudScale Infra India Pvt Ltd", "29AABCC1234D1Z7", "CS-2026-1041", "2026-12-05", "INV", 82000.0, 14760.0, 96760.0, created_bills["CS-2026-1041"][0], "matched", "accepted", "2026-12", 0, 1, "Matched with books; eligible ITC"),
        ("WeWork Space India Pvt Ltd", "29AABCW9012F1ZB", "WW-BLR-8842", "2026-12-03", "INV", 120000.0, 21600.0, 141600.0, created_bills["WW-BLR-8842"][0], "matched", "pending", "2026-12", 0, 1, "Ready to accept before GSTR-3B filing"),
        ("Desai & Rao Chartered Accountants", "27AAFFD5678E1ZA", "DR-CA-2612", "2026-12-18", "INV", 48000.0, 8640.0, 56640.0, created_bills["DR-CA-2612"][0], "amount_mismatch", "pending", "2026-12", 0, 0, "Supplier reported ₹48,000 vs ₹45,000 in books"),
        ("CloudScale Infra India Pvt Ltd", "29AABCC1234D1Z7", "CN-CS-091", "2026-11-28", "CN", 5000.0, 900.0, 5900.0, None, "missing_in_books", "pending", "2026-11", 1, 1, "Credit note already held pending 1 tax period — action required before next GSTR-3B"),
    ]
    for sname, sgstin, ino, idate, dtype, tax, gst_amt, tot, b_id, bmatch, action, period, held, elig, notes in ims_rows:
        conn.execute(
            """
            INSERT INTO ims_items (
                id, tenant_id, supplier_name, supplier_gstin, invoice_number, invoice_date, doc_type,
                taxable_amount, gst_amount, total_amount, books_bill_id, books_match_status,
                ims_action, tax_period, pending_periods_held, gstr3b_filed, itc_eligible, notes, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, ?)
            """,
            (new_id("ims"), tenant_id, sname, sgstin, ino, idate, dtype, tax, gst_amt, tot, b_id, bmatch, action, period, held, elig, notes, now),
        )

    # Compliance calendar tasks
    tasks = [
        ("TDS Deposit (194C / 194J / 194I)", "TDS", "2026-12", "2027-01-07", "ready", 23000.0, "Accountant"),
        ("GSTR-1 Outward Supplies", "GST", "2026-12", "2027-01-11", "ready", 0.0, "CA"),
        ("GST IMS Review & Recomputation", "GST", "2026-12", "2027-01-14", "attention", 0.0, "CA"),
        ("PF ECR & ESIC Contribution Export", "PF/ESI", "2026-12", "2027-01-15", "in_progress", 48200.0, "HR / Accountant"),
        ("GSTR-3B Summary Filing & Set-off", "GST", "2026-12", "2027-01-20", "in_progress", 134640.0, "CA"),
        ("MCA Rule 3(1) Edit Log Verification", "MCA", "FY 26-27", "2027-01-31", "filed", 0.0, "CA"),
    ]
    for title, cat, period, due, status, liab, role in tasks:
        conn.execute(
            """
            INSERT INTO compliance_tasks (id, tenant_id, title, category, tax_period, due_date, status, estimated_liability, owner_role, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (new_id("cmp"), tenant_id, title, cat, period, due, status, liab, role, now),
        )

    write_audit(
        conn,
        tenant_id=tenant_id,
        entity_type="tenant",
        entity_id=tenant_id,
        action="TENANT_INITIALIZED",
        actor="ArthaOps Provisioner",
        actor_role="System",
        diff={"gstin": gstin, "state_code": state_code, "rule_version": RULE_VERSION},
    )


def ensure_seeded() -> None:
    init_db()
    with db_tx() as conn:
        count = conn.execute("SELECT COUNT(*) AS c FROM tenants").fetchone()["c"]
        if count == 0:
            from .firestore_sync import hydrate_from_firestore
            hydrate_from_firestore(conn)
            backfill_bill_balances(conn)
            count = conn.execute("SELECT COUNT(*) AS c FROM tenants").fetchone()["c"]
        if count > 0:
            # Ensure existing tenants also have full STANDARD_COA and default integration rows after schema upgrade
            for r in conn.execute("SELECT id FROM tenants").fetchall():
                for code, acc_name, acc_type in STANDARD_COA:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO accounts (id, tenant_id, code, name, type, is_system)
                        VALUES (?, ?, ?, ?, ?, 1)
                        """,
                        (new_id("acc"), r["id"], code, acc_name, acc_type),
                    )
                for item in INTEGRATION_CATALOG:
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO integrations (
                            id, tenant_id, provider_key, display_name, status, environment,
                            endpoint_url, account_identifier, secret_hint, secret_sha256, config_json, updated_at
                        ) VALUES (?, ?, ?, ?, 'disconnected', 'sandbox', ?, NULL, NULL, NULL, '{}', ?)
                        """,
                        (new_id("int"), r["id"], item["provider_key"], item["display_name"], item["default_endpoint"], utc_now()),
                    )
            return

        _seed_tenant_data(
            conn,
            "ten_meridian",
            "Meridian Tech Solutions Pvt Ltd",
            "29AABCM4521R1Z0",
            "AABCM4521R",
            "29",
            "Karnataka",
            4500.0,
        )
        _seed_tenant_data(
            conn,
            "ten_vayu",
            "Vayu Cloud Advisory LLP",
            "27AABFV7890P1Z7",
            "AABFV7890P",
            "27",
            "Maharashtra",
            4000.0,
        )
        _seed_tenant_data(
            conn,
            "ten_kaveri",
            "Kaveri Digital Studio Pvt Ltd",
            "33AABCK3322Q1ZI",
            "AABCK3322Q",
            "33",
            "Tamil Nadu",
            3500.0,
        )
