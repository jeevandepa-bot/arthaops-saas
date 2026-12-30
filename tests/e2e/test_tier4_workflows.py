"""
Tier 4 E2E Tests: Realistic Indian SME / CA End-to-End Monthly AP Close Scenarios.

Strictly opaque-box: communicates only via HTTP against the live uvicorn server.
"""

import csv
import io
import unittest
import uuid
import xml.etree.ElementTree as ET

from tests.e2e.harness import E2ETestCase


class TestTier4Workflows(E2ETestCase):
    def test_w01_sme_monthly_ap_close_multi_vendor_batch_and_tds_challan(self):
        # 1. Onboard SME tenant
        t = self.create_tenant(name="Bharati Precision Components Pvt Ltd", opening_bank_balance=8000000.0)

        # 2. Onboard 3 vendors across 194J_PROF, 194C, 194I_PLANT
        v_ca = self.create_vendor(t["id"], name="Mehta & Associates CA", default_tds_section="194J_PROF")
        v_con = self.create_vendor(t["id"], name="Shakti Freight Movers", default_tds_section="194C")
        v_plt = self.create_vendor(t["id"], name="Kirloskar Rental Cranes", default_tds_section="194I_PLANT")

        # 3. Book & approve-post 3 bills
        b_ca = self.create_and_post_bill(t["id"], v_ca, taxable_amount=100000.0, gst_rate=18.0, tds_section="194J_PROF")
        b_con = self.create_and_post_bill(t["id"], v_con, taxable_amount=50000.0, gst_rate=18.0, tds_section="194C")
        b_plt = self.create_and_post_bill(t["id"], v_plt, taxable_amount=80000.0, gst_rate=18.0, tds_section="194I_PLANT")

        # 4. Maker creates & schedules NEFT batch
        items = [
            {"bill_id": b_ca["id"], "amount": float(b_ca["balance_due"])},
            {"bill_id": b_con["id"], "amount": float(b_con["balance_due"])},
            {"bill_id": b_plt["id"], "amount": float(b_plt["balance_due"])},
        ]
        st_b, b_res = self.post_json(
            "/api/payment-batches",
            {
                "tenant_id": t["id"],
                "scheduled_date": "2026-12-28",
                "payment_mode": "NEFT",
                "creator_id": "Rohan Mehta (Maker)",
                "items": items,
            },
        )
        self.assertIn(st_b, (200, 201))
        batch = b_res.get("batch", b_res)
        self.post_json(f"/api/payment-batches/{batch['id']}/schedule", {"actor": "Rohan Mehta (Maker)"})

        # 5. Checker approves -> exports ICICI_CIB CSV -> executes with UTR
        self.post_json(f"/api/payment-batches/{batch['id']}/approve", {"approver_id": "Priya Nair (Checker)"})
        st_csv, _, icici_csv = self.get_text(
            "/api/exports/payout-batch-csv",
            {"tenant_id": t["id"], "batch_id": batch["id"], "bank_format": "ICICI_CIB"},
        )
        self.assertEqual(st_csv, 200)
        self.assertGreaterEqual(len(icici_csv.strip().splitlines()), 4)

        self.post_json(
            f"/api/payment-batches/{batch['id']}/execute",
            {"actor": "Priya Nair (Checker)", "utr_ref": f"ICIC{uuid.uuid4().hex[:10].upper()}"},
        )

        # 6. Deposit ITNS 281 TDS challans
        for sec, amt, ser in [("194J_PROF", 10000.0, "10001"), ("194C", 1000.0, "10002"), ("194I_PLANT", 1600.0, "10003")]:
            st_ch, _ = self.post_json(
                "/api/tds/challans",
                {
                    "tenant_id": t["id"],
                    "tax_period": "2026-12",
                    "fy": "2026-27",
                    "quarter": "Q3",
                    "tds_section": sec,
                    "bsr_code": "0510002",
                    "challan_serial_no": ser,
                    "deposit_date": "2027-01-06",
                    "tds_amount": amt,
                },
            )
            self.assertIn(st_ch, (200, 201))

        # 7. Verify AP aging = 0, TallyPrime XML valid, all vouchers balanced
        _, aging = self.get_json("/api/payables/aging", {"tenant_id": t["id"]})
        self.assertAlmostEqual(float(aging.get("ap_total", 0)), 0.0, places=2)

        _, vouchers = self.get_json("/api/vouchers", {"tenant_id": t["id"]})
        for vc in vouchers:
            self.assert_voucher_balanced(vc)

        st_xml, _, xml_text = self.get_text("/api/exports/tally-xml", {"tenant_id": t["id"]})
        self.assertEqual(st_xml, 200)
        self.assertEqual(ET.fromstring(xml_text).tag, "ENVELOPE")

    def test_w02_msme_43bh_priority_triage_and_fy_end_compliance(self):
        t = self.create_tenant(name="Kaveri Auto Ancillaries")
        v_msme = self.create_vendor(
            t["id"],
            name="Sri Sai Precision Micro",
            msme_udyam_number="UDYAM-KA-02-0033445",
            msme_category="Micro",
            msme_activity="Manufacturing",
            msme_credit_days=45,
            default_tds_section="NONE",
        )
        v_exempt = self.create_vendor(
            t["id"],
            name="Metro Wholesale Traders",
            msme_udyam_number="UDYAM-KA-02-0088990",
            msme_category="Medium",
            msme_activity="Trading",
            msme_credit_days=60,
            default_tds_section="NONE",
        )

        b_msme = self.create_and_post_bill(
            t["id"],
            v_msme,
            taxable_amount=120000.0,
            gst_rate=18.0,
            tds_section="NONE",
            invoice_date="2027-02-10",
            acceptance_date="2027-02-10",
            due_date="2027-03-27",
        )
        self.create_and_post_bill(
            t["id"],
            v_exempt,
            taxable_amount=80000.0,
            gst_rate=18.0,
            tds_section="NONE",
            invoice_date="2027-02-01",
            acceptance_date="2027-02-01",
            due_date="2027-03-20",
        )

        # Before settlement at FY end 2027-03-31: Micro Manufacturing is overdue
        _, aging1 = self.get_json("/api/payables/aging", {"tenant_id": t["id"], "as_of_date": "2027-03-31"})
        self.assertAlmostEqual(float(aging1.get("msme_overdue_total", 0)), float(b_msme["balance_due"]), places=2)

        # Settle MSME bill via IMPS (<= 5L) before FY close
        st_pay, _ = self.post_json(
            "/api/payments/vendors",
            {
                "tenant_id": t["id"],
                "vendor_id": v_msme["id"],
                "payment_date": "2027-03-26",
                "payment_mode": "IMPS",
                "allocations": [{"bill_id": b_msme["id"], "amount": float(b_msme["balance_due"])}],
            },
        )
        self.assertIn(st_pay, (200, 201))

        _, aging2 = self.get_json("/api/payables/aging", {"tenant_id": t["id"], "as_of_date": "2027-03-31"})
        self.assertAlmostEqual(float(aging2.get("msme_overdue_total", 0)), 0.0, places=2)

    def test_w03_vendor_advance_credit_note_and_upi_settlement(self):
        t = self.create_tenant(name="Deccan SaaS Solutions")
        v = self.create_vendor(
            t["id"],
            name="Zest Cloud Design Studio",
            default_tds_section="194J_TECH",
            upi_vpa="zestdesign@okicici",
        )
        # 1. Book bill: 80,000 + 18% GST = 94,400; 2% TDS = 1,600; net_payable = 92,800
        bill = self.create_and_post_bill(t["id"], v, taxable_amount=80000.0, gst_rate=18.0, tds_section="194J_TECH")

        # 2. Create & apply 20,000 Advance + 12,800 Credit Note
        _, adv_res = self.post_json(
            "/api/vendor-credits",
            {
                "tenant_id": t["id"],
                "vendor_id": v["id"],
                "credit_type": "ADVANCE",
                "reference_number": "ADV-DEC-01",
                "credit_date": "2026-12-02",
                "total_amount": 20000.0,
            },
        )
        adv = adv_res.get("vendor_credit", adv_res)
        self.post_json(
            f"/api/vendor-credits/{adv['id']}/apply",
            {"tenant_id": t["id"], "allocations": [{"bill_id": bill["id"], "amount": 20000.0}]},
        )

        _, cn_res = self.post_json(
            "/api/vendor-credits",
            {
                "tenant_id": t["id"],
                "vendor_id": v["id"],
                "credit_type": "CREDIT_NOTE",
                "reference_number": "CN-DEC-01",
                "credit_date": "2026-12-12",
                "total_amount": 12800.0,
            },
        )
        cn = cn_res.get("vendor_credit", cn_res)
        self.post_json(
            f"/api/vendor-credits/{cn['id']}/apply",
            {"tenant_id": t["id"], "allocations": [{"bill_id": bill["id"], "amount": 12800.0}]},
        )

        # 3. Settle remaining 60,000 via UPI (<= 1,00,000 with VPA)
        st_pay, _ = self.post_json(
            "/api/payments/vendors",
            {
                "tenant_id": t["id"],
                "vendor_id": v["id"],
                "payment_date": "2026-12-19",
                "payment_mode": "UPI",
                "allocations": [{"bill_id": bill["id"], "amount": 60000.0}],
            },
        )
        self.assertIn(st_pay, (200, 201))

        _, summary = self.get_json(f"/api/vendors/{v['id']}/summary", {"tenant_id": t["id"]})
        self.assertAlmostEqual(float(summary.get("open_balance", 0)), 0.0, places=2)

    def test_w04_beneficiary_fraud_control_and_payout_return_recovery(self):
        t = self.create_tenant(name="Narmada Infra Projects")
        v = self.create_vendor(t["id"], default_tds_section="NONE")
        bill = self.create_and_post_bill(t["id"], v, taxable_amount=75000.0, gst_rate=0.0, tds_section="NONE")

        # Bank details changed -> hard gate blocks
        self.post_json(
            f"/api/vendors/{v['id']}/bank-details",
            {"bank_account_number": "909080807070", "bank_ifsc": "SBIN0001122"},
        )
        st_blk, _ = self.post_json(
            "/api/payment-batches",
            {
                "tenant_id": t["id"],
                "scheduled_date": "2026-12-20",
                "payment_mode": "NEFT",
                "creator_id": "Rohan Mehta (Maker)",
                "items": [{"bill_id": bill["id"], "amount": 75000.0}],
            },
        )
        self.assertEqual(st_blk, 409)

        # Checker verifies beneficiary
        self.post_json(
            f"/api/vendors/{v['id']}/verify-beneficiary",
            {"actor": "Priya Nair (Checker)", "actor_role": "Checker"},
        )

        # Batch 1 executes then reverses (bank return)
        _, b1_res = self.post_json(
            "/api/payment-batches",
            {
                "tenant_id": t["id"],
                "scheduled_date": "2026-12-20",
                "payment_mode": "NEFT",
                "creator_id": "Rohan Mehta (Maker)",
                "items": [{"bill_id": bill["id"], "amount": 75000.0}],
            },
        )
        b1 = b1_res.get("batch", b1_res)
        self.post_json(f"/api/payment-batches/{b1['id']}/schedule", {"actor": "Rohan Mehta (Maker)"})
        self.post_json(f"/api/payment-batches/{b1['id']}/approve", {"approver_id": "Priya Nair (Checker)"})
        self.post_json(f"/api/payment-batches/{b1['id']}/execute", {"actor": "Priya Nair (Checker)", "utr_ref": "UTRRET01"})
        self.post_json(
            f"/api/payment-batches/{b1['id']}/fail-or-reverse",
            {"action": "REVERSED", "reason": "NACH/NEFT return", "actor": "Priya Nair (Checker)"},
        )

        # Batch 2 re-schedules and succeeds
        _, b2_res = self.post_json(
            "/api/payment-batches",
            {
                "tenant_id": t["id"],
                "scheduled_date": "2026-12-22",
                "payment_mode": "NEFT",
                "creator_id": "Rohan Mehta (Maker)",
                "items": [{"bill_id": bill["id"], "amount": 75000.0}],
            },
        )
        b2 = b2_res.get("batch", b2_res)
        self.post_json(f"/api/payment-batches/{b2['id']}/schedule", {"actor": "Rohan Mehta (Maker)"})
        self.post_json(f"/api/payment-batches/{b2['id']}/approve", {"approver_id": "Priya Nair (Checker)"})
        st_ok, _ = self.post_json(
            f"/api/payment-batches/{b2['id']}/execute",
            {"actor": "Priya Nair (Checker)", "utr_ref": "UTRRET02"},
        )
        self.assertEqual(st_ok, 200)

    def test_w05_ca_quarterly_26q_and_multi_rail_treasury_run(self):
        t = self.create_tenant(name="Vindhya Manufacturing Ltd", opening_bank_balance=10000000.0)
        v_upi = self.create_vendor(t["id"], default_tds_section="194C", upi_vpa="small@ybl")
        v_rtgs = self.create_vendor(t["id"], default_tds_section="194J_PROF")
        v_206 = self.create_vendor(t["id"], default_tds_section="194C", pan_status="inoperative")

        b_upi = self.create_and_post_bill(t["id"], v_upi, taxable_amount=40000.0, gst_rate=0.0, tds_section="194C")
        b_rtgs = self.create_and_post_bill(t["id"], v_rtgs, taxable_amount=300000.0, gst_rate=18.0, tds_section="194J_PROF")
        b_206 = self.create_and_post_bill(t["id"], v_206, taxable_amount=50000.0, gst_rate=0.0, tds_section="194C")

        # Settle across UPI, RTGS, NEFT
        self.post_json(
            "/api/payments/vendors",
            {
                "tenant_id": t["id"],
                "vendor_id": v_upi["id"],
                "payment_date": "2026-12-20",
                "payment_mode": "UPI",
                "allocations": [{"bill_id": b_upi["id"], "amount": float(b_upi["balance_due"])}],
            },
        )
        self.post_json(
            "/api/payments/vendors",
            {
                "tenant_id": t["id"],
                "vendor_id": v_rtgs["id"],
                "payment_date": "2026-12-20",
                "payment_mode": "RTGS",
                "allocations": [{"bill_id": b_rtgs["id"], "amount": float(b_rtgs["balance_due"])}],
            },
        )
        self.post_json(
            "/api/payments/vendors",
            {
                "tenant_id": t["id"],
                "vendor_id": v_206["id"],
                "payment_date": "2026-12-20",
                "payment_mode": "NEFT",
                "allocations": [{"bill_id": b_206["id"], "amount": float(b_206["balance_due"])}],
            },
        )

        # Export Form 26Q CSV, Purchase Register CSV, Audit Log CSV, Tally XML
        st_26q, _, csv_26q = self.get_text("/api/exports/tds-26q-csv", {"tenant_id": t["id"]})
        self.assertEqual(st_26q, 200)
        rows = list(csv.reader(io.StringIO(csv_26q)))
        self.assertGreaterEqual(len(rows), 4)

        st_pr, _, pr_csv = self.get_text("/api/exports/purchase-register-csv", {"tenant_id": t["id"]})
        self.assertEqual(st_pr, 200)
        self.assertGreaterEqual(len(pr_csv.strip().splitlines()), 4)

        st_aud, _, aud_csv = self.get_text("/api/exports/audit-log-csv", {"tenant_id": t["id"]})
        self.assertEqual(st_aud, 200)
        self.assertGreaterEqual(len(aud_csv.strip().splitlines()), 4)

        st_xml, _, xml_txt = self.get_text("/api/exports/tally-xml", {"tenant_id": t["id"]})
        self.assertEqual(st_xml, 200)
        self.assertEqual(ET.fromstring(xml_txt).tag, "ENVELOPE")


if __name__ == "__main__":
    unittest.main()
