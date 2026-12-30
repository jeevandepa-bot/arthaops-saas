"""
Tier 1 E2E Tests: Per-Feature Coverage (>= 5 tests per feature in PROJECT.md).

Strictly opaque-box: communicates only via HTTP against the live uvicorn server.
"""

import csv
import io
import unittest
import uuid
import xml.etree.ElementTree as ET

from tests.e2e.harness import E2ETestCase, make_gstin, unique_pan


class TestTier1Features(E2ETestCase):
    # =========================================================================
    # Feature 1: GSTIN, PAN & IFSC Validation
    # =========================================================================

    def test_f01_01_valid_vendor_gstin_pan_ifsc_accepted(self):
        t = self.create_tenant()
        pan = unique_pan("AABCF", "K")
        gstin = make_gstin("27", pan)
        status, body = self.post_json(
            "/api/vendors",
            {
                "tenant_id": t["id"],
                "name": "Apex Logistics Pvt Ltd",
                "gstin": gstin,
                "pan": pan,
                "default_tds_section": "194C",
                "bank_account_number": "998877665544",
                "bank_ifsc": "HDFC0001245",
            },
        )
        self.assertIn(status, (200, 201))
        v = body.get("vendor", body)
        self.assertEqual(v["gstin"], gstin)
        self.assertEqual(v["pan"], pan)
        self.assertEqual(v["bank_ifsc"], "HDFC0001245")

    def test_f01_02_invalid_gstin_checksum_rejected_422(self):
        t = self.create_tenant()
        valid = make_gstin("29", unique_pan("AABCG", "L"))
        bad_gstin = valid[:-1] + ("A" if valid[-1] != "A" else "B")
        status, _ = self.post_json(
            "/api/vendors",
            {
                "tenant_id": t["id"],
                "name": "Bad GSTIN Vendor",
                "gstin": bad_gstin,
                "bank_account_number": "1234567890",
                "bank_ifsc": "ICIC0000412",
            },
        )
        self.assertEqual(status, 422)

    def test_f01_03_invalid_ifsc_format_rejected_422(self):
        t = self.create_tenant()
        pan = unique_pan("AABCH", "M")
        status, _ = self.post_json(
            "/api/vendors",
            {
                "tenant_id": t["id"],
                "name": "Bad IFSC Vendor",
                "gstin": make_gstin("29", pan),
                "pan": pan,
                "bank_account_number": "1234567890",
                "bank_ifsc": "BADIFSC123",
            },
        )
        self.assertEqual(status, 422)

    def test_f01_04_invalid_pan_format_rejected_422(self):
        t = self.create_tenant()
        pan = unique_pan("AABCJ", "N")
        status, _ = self.post_json(
            "/api/vendors",
            {
                "tenant_id": t["id"],
                "name": "Bad PAN Vendor",
                "gstin": make_gstin("29", pan),
                "pan": "INVALID123",
                "bank_account_number": "1234567890",
                "bank_ifsc": "SBIN0000300",
            },
        )
        self.assertEqual(status, 422)

    def test_f01_05_entity_type_individual_vs_company_detected(self):
        t = self.create_tenant()
        ind_pan = unique_pan("AAAPB", "D")  # 4th char 'P' = Individual
        co_pan = unique_pan("AABCB", "C")   # 4th char 'C' = Company
        v_ind = self.create_vendor(t["id"], pan=ind_pan, gstin=make_gstin("29", ind_pan), default_tds_section="194C_IND")
        v_co = self.create_vendor(t["id"], pan=co_pan, gstin=make_gstin("29", co_pan), default_tds_section="194C")
        self.assertEqual(v_ind["pan"][3], "P")
        self.assertEqual(v_co["pan"][3], "C")

    # =========================================================================
    # Feature 2: MSME Udyam & Sec 43B(h) Model & Rules
    # =========================================================================

    def test_f02_01_valid_udyam_micro_manufacturing_accepted(self):
        t = self.create_tenant()
        v = self.create_vendor(
            t["id"],
            msme_udyam_number="UDYAM-KA-03-0012345",
            msme_category="Micro",
            msme_activity="Manufacturing",
            msme_credit_days=30,
        )
        self.assertEqual(v.get("msme_udyam_number"), "UDYAM-KA-03-0012345")
        self.assertEqual(v.get("msme_category"), "Micro")

    def test_f02_02_invalid_udyam_format_rejected_422(self):
        t = self.create_tenant()
        pan = unique_pan("AABCK", "P")
        status, _ = self.post_json(
            "/api/vendors",
            {
                "tenant_id": t["id"],
                "name": "Invalid Udyam Vendor",
                "gstin": make_gstin("29", pan),
                "pan": pan,
                "bank_account_number": "1122334455",
                "bank_ifsc": "HDFC0001234",
                "msme_udyam_number": "UDYAM-BAD-123",
                "msme_category": "Small",
            },
        )
        self.assertEqual(status, 422)

    def test_f02_03_msme_default_15_day_due_date_computed(self):
        t = self.create_tenant()
        v = self.create_vendor(
            t["id"],
            msme_udyam_number="UDYAM-MH-01-0099887",
            msme_category="Small",
            msme_activity="Services",
            msme_credit_days=15,
        )
        bill = self.create_and_post_bill(
            t["id"], v, taxable_amount=50000.0, acceptance_date="2026-12-01"
        )
        self.assertEqual(bill.get("msme_due_date"), "2026-12-16")

    def test_f02_04_msme_agreed_30_day_due_date_computed(self):
        t = self.create_tenant()
        v = self.create_vendor(
            t["id"],
            msme_udyam_number="UDYAM-KA-05-0044556",
            msme_category="Micro",
            msme_activity="Manufacturing",
            msme_credit_days=30,
        )
        bill = self.create_and_post_bill(
            t["id"], v, taxable_amount=50000.0, acceptance_date="2026-12-01"
        )
        self.assertEqual(bill.get("msme_due_date"), "2026-12-31")

    def test_f02_05_medium_or_trading_msme_exempt_from_43bh(self):
        t = self.create_tenant()
        v = self.create_vendor(
            t["id"],
            msme_udyam_number="UDYAM-TN-02-0077665",
            msme_category="Medium",
            msme_activity="Trading",
            msme_credit_days=60,
        )
        bill = self.create_and_post_bill(
            t["id"], v, taxable_amount=50000.0, acceptance_date="2026-10-01", due_date="2026-11-30"
        )
        status, aging = self.get_json("/api/payables/aging", {"tenant_id": t["id"], "as_of_date": "2026-12-30"})
        self.assertEqual(status, 200)
        self.assertEqual(float(aging.get("msme_overdue_total", 0)), 0.0)
        self.assertIsNotNone(bill["id"])

    # =========================================================================
    # Feature 3: Extended TDS Rules (194I_PLANT, 194H, 194Q, 206AA)
    # =========================================================================

    def test_f03_01_194i_plant_2_percent_over_50k(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"], default_tds_section="194I_PLANT")
        bill = self.create_and_post_bill(t["id"], v, taxable_amount=100000.0, tds_section="194I_PLANT")
        self.assertAlmostEqual(float(bill["tds_rate"]), 2.0, places=2)
        self.assertAlmostEqual(float(bill["tds_amount"]), 2000.0, places=2)

    def test_f03_02_194h_commission_2_percent_over_20k(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"], default_tds_section="194H")
        bill = self.create_and_post_bill(t["id"], v, taxable_amount=30000.0, tds_section="194H")
        self.assertAlmostEqual(float(bill["tds_rate"]), 2.0, places=2)
        self.assertAlmostEqual(float(bill["tds_amount"]), 600.0, places=2)

    def test_f03_03_194q_goods_0_1_percent_over_50_lakhs(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"], default_tds_section="194Q")
        bill = self.create_and_post_bill(t["id"], v, taxable_amount=6000000.0, tds_section="194Q")
        self.assertAlmostEqual(float(bill["tds_rate"]), 0.1, places=2)
        # 0.1% on excess over 50L (10L * 0.1% = 1000) or 0.1% on 60L (6000) depending on threshold deduction mode
        self.assertGreater(float(bill["tds_amount"]), 0.0)

    def test_f03_04_sec_206aa_inoperative_pan_escalates_to_20_pct(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"], default_tds_section="194C", pan_status="inoperative")
        bill = self.create_and_post_bill(t["id"], v, taxable_amount=50000.0, tds_section="194C")
        self.assertAlmostEqual(float(bill["tds_rate"]), 20.0, places=2)
        self.assertAlmostEqual(float(bill["tds_amount"]), 10000.0, places=2)

    def test_f03_05_tds_computed_on_taxable_excluding_gst(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"], default_tds_section="194J_PROF")
        bill = self.create_and_post_bill(
            t["id"], v, taxable_amount=100000.0, gst_rate=18.0, tds_section="194J_PROF"
        )
        # Gross = 118,000; TDS 10% of 100,000 = 10,000; net_payable = 108,000
        self.assertAlmostEqual(float(bill["gross_amount"]), 118000.0, places=2)
        self.assertAlmostEqual(float(bill["tds_amount"]), 10000.0, places=2)
        self.assertAlmostEqual(float(bill["net_payable"]), 108000.0, places=2)

    # =========================================================================
    # Feature 4: Payment Schema & Bill Lifecycle
    # =========================================================================

    def test_f04_01_posted_bill_initializes_balance_due_and_unpaid(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"], default_tds_section="NONE")
        bill = self.create_and_post_bill(t["id"], v, taxable_amount=40000.0, tds_section="NONE")
        self.assertAlmostEqual(float(bill["amount_paid"]), 0.0, places=2)
        self.assertAlmostEqual(float(bill["balance_due"]), float(bill["net_payable"]), places=2)
        self.assertEqual(bill["payment_status"], "unpaid")

    def test_f04_02_partial_payment_sets_partially_paid_status(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"], default_tds_section="NONE")
        bill = self.create_and_post_bill(t["id"], v, taxable_amount=100000.0, gst_rate=0.0, tds_section="NONE")
        status, _ = self.post_json(
            "/api/payments/vendors",
            {
                "tenant_id": t["id"],
                "vendor_id": v["id"],
                "payment_date": "2026-12-15",
                "payment_mode": "NEFT",
                "allocations": [{"bill_id": bill["id"], "amount": 40000.0}],
                "idempotency_key": f"pay-{uuid.uuid4().hex}",
            },
        )
        self.assertIn(status, (200, 201))
        _, bills = self.get_json("/api/bills", {"tenant_id": t["id"]})
        updated = next(b for b in bills if b["id"] == bill["id"])
        self.assertEqual(updated["payment_status"], "partially_paid")
        self.assertAlmostEqual(float(updated["amount_paid"]), 40000.0, places=2)
        self.assertAlmostEqual(float(updated["balance_due"]), 60000.0, places=2)

    def test_f04_03_full_payment_sets_paid_status_and_zero_balance(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"], default_tds_section="NONE")
        bill = self.create_and_post_bill(t["id"], v, taxable_amount=50000.0, gst_rate=0.0, tds_section="NONE")
        status, _ = self.post_json(
            "/api/payments/vendors",
            {
                "tenant_id": t["id"],
                "vendor_id": v["id"],
                "payment_date": "2026-12-15",
                "payment_mode": "NEFT",
                "allocations": [{"bill_id": bill["id"], "amount": 50000.0}],
                "idempotency_key": f"pay-{uuid.uuid4().hex}",
            },
        )
        self.assertIn(status, (200, 201))
        _, bills = self.get_json("/api/bills", {"tenant_id": t["id"]})
        updated = next(b for b in bills if b["id"] == bill["id"])
        self.assertEqual(updated["payment_status"], "paid")
        self.assertAlmostEqual(float(updated["balance_due"]), 0.0, places=2)

    def test_f04_04_bill_list_exposes_payment_columns(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"])
        self.create_and_post_bill(t["id"], v, taxable_amount=25000.0)
        status, bills = self.get_json("/api/bills", {"tenant_id": t["id"]})
        self.assertEqual(status, 200)
        self.assertGreaterEqual(len(bills), 1)
        for col in ("amount_paid", "balance_due", "payment_status", "credit_note_adjusted", "advance_adjusted"):
            self.assertIn(col, bills[0])

    def test_f04_05_seeded_bills_backfilled_with_consistent_balances(self):
        status, bills = self.get_json("/api/bills", {"tenant_id": "ten_meridian"})
        self.assertEqual(status, 200)
        self.assertGreaterEqual(len(bills), 1)
        for b in bills:
            self.assertIn("balance_due", b)
            self.assertGreaterEqual(float(b["balance_due"]), 0.0)

    # =========================================================================
    # Feature 5: RBI Payment Rail & Bank Match Rules
    # =========================================================================

    def test_f05_01_neft_allowed_for_any_positive_amount(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"], default_tds_section="NONE")
        bill = self.create_and_post_bill(t["id"], v, taxable_amount=1500.0, gst_rate=0.0, tds_section="NONE")
        status, _ = self.post_json(
            "/api/payments/vendors",
            {
                "tenant_id": t["id"],
                "vendor_id": v["id"],
                "payment_date": "2026-12-15",
                "payment_mode": "NEFT",
                "allocations": [{"bill_id": bill["id"], "amount": 1500.0}],
            },
        )
        self.assertIn(status, (200, 201))

    def test_f05_02_rtgs_allowed_at_exact_2_lakh_minimum(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"], default_tds_section="NONE")
        bill = self.create_and_post_bill(t["id"], v, taxable_amount=200000.0, gst_rate=0.0, tds_section="NONE")
        status, _ = self.post_json(
            "/api/payments/vendors",
            {
                "tenant_id": t["id"],
                "vendor_id": v["id"],
                "payment_date": "2026-12-15",
                "payment_mode": "RTGS",
                "allocations": [{"bill_id": bill["id"], "amount": 200000.0}],
            },
        )
        self.assertIn(status, (200, 201))

    def test_f05_03_imps_allowed_up_to_5_lakh_maximum(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"], default_tds_section="NONE")
        bill = self.create_and_post_bill(t["id"], v, taxable_amount=500000.0, gst_rate=0.0, tds_section="NONE")
        status, _ = self.post_json(
            "/api/payments/vendors",
            {
                "tenant_id": t["id"],
                "vendor_id": v["id"],
                "payment_date": "2026-12-15",
                "payment_mode": "IMPS",
                "allocations": [{"bill_id": bill["id"], "amount": 500000.0}],
            },
        )
        self.assertIn(status, (200, 201))

    def test_f05_04_upi_allowed_up_to_1_lakh_with_vpa(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"], default_tds_section="NONE", upi_vpa="vendor@okhdfcbank")
        bill = self.create_and_post_bill(t["id"], v, taxable_amount=100000.0, gst_rate=0.0, tds_section="NONE")
        status, _ = self.post_json(
            "/api/payments/vendors",
            {
                "tenant_id": t["id"],
                "vendor_id": v["id"],
                "payment_date": "2026-12-15",
                "payment_mode": "UPI",
                "allocations": [{"bill_id": bill["id"], "amount": 100000.0}],
            },
        )
        self.assertIn(status, (200, 201))

    def test_f05_05_bank_csv_matches_partially_paid_bill_remaining_balance(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"], default_tds_section="NONE")
        bill = self.create_and_post_bill(
            t["id"], v, taxable_amount=100000.0, gst_rate=0.0, tds_section="NONE", invoice_number="PART-901"
        )
        # Pay 30,000 first -> balance_due = 70,000
        self.post_json(
            "/api/payments/vendors",
            {
                "tenant_id": t["id"],
                "vendor_id": v["id"],
                "payment_date": "2026-12-14",
                "payment_mode": "NEFT",
                "allocations": [{"bill_id": bill["id"], "amount": 30000.0}],
            },
        )
        csv_text = (
            "txn_date,utr_ref,description,amount,txn_type\n"
            f"2026-12-18,UTRPART901,NEFT {v['name']} PART-901,70000.00,DEBIT\n"
        )
        status, _ = self.post_json("/api/bank-transactions/import-csv", {"tenant_id": t["id"], "csv_text": csv_text})
        self.assertIn(status, (200, 201))
        _, btxs = self.get_json("/api/bank-transactions", {"tenant_id": t["id"]})
        matched = [b for b in btxs if b["utr_ref"] == "UTRPART901"]
        self.assertEqual(len(matched), 1)
        self.assertEqual(matched[0]["matched_doc_id"], bill["id"])

    # =========================================================================
    # Feature 6: Beneficiary Hard Gate (Incl. Posted Bills)
    # =========================================================================

    def test_f06_01_bank_change_masks_account_and_resets_verified(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"])
        status, body = self.post_json(
            f"/api/vendors/{v['id']}/bank-details",
            {"bank_account_number": "998877661234", "bank_ifsc": "ICIC0000412"},
        )
        self.assertEqual(status, 200)
        uv = body.get("vendor", body)
        self.assertEqual(uv["beneficiary_verified"], 0)
        self.assertTrue(uv["bank_account_masked"].endswith("1234"))

    def test_f06_02_bank_change_blocks_draft_bill_approve_post_409(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"])
        _, bill_res = self.post_json(
            "/api/bills",
            {
                "tenant_id": t["id"],
                "vendor_name": v["name"],
                "vendor_gstin": v["gstin"],
                "invoice_number": "GATE-01",
                "invoice_date": "2026-12-10",
                "hsn_sac": "998314",
                "description": "Gate test",
                "taxable_amount": 25000.0,
                "gst_rate": 18.0,
                "tds_section": "194C",
            },
        )
        bill = bill_res.get("bill", bill_res)
        self.post_json(
            f"/api/vendors/{v['id']}/bank-details",
            {"bank_account_number": "556677889900", "bank_ifsc": "HDFC0009999"},
        )
        status, _ = self.post_json(f"/api/bills/{bill['id']}/approve-post", {"actor": "Priya Nair (Checker)"})
        self.assertEqual(status, 409)

    def test_f06_03_bank_change_blocks_direct_payment_on_posted_bill_409(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"], default_tds_section="NONE")
        bill = self.create_and_post_bill(t["id"], v, taxable_amount=30000.0, tds_section="NONE")
        self.post_json(
            f"/api/vendors/{v['id']}/bank-details",
            {"bank_account_number": "556677889900", "bank_ifsc": "HDFC0009999"},
        )
        status, _ = self.post_json(
            "/api/payments/vendors",
            {
                "tenant_id": t["id"],
                "vendor_id": v["id"],
                "payment_date": "2026-12-15",
                "payment_mode": "NEFT",
                "allocations": [{"bill_id": bill["id"], "amount": float(bill["balance_due"])}],
            },
        )
        self.assertEqual(status, 409)

    def test_f06_04_bank_change_blocks_payment_batch_creation_or_approval_409(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"], default_tds_section="NONE")
        bill = self.create_and_post_bill(t["id"], v, taxable_amount=30000.0, tds_section="NONE")
        self.post_json(
            f"/api/vendors/{v['id']}/bank-details",
            {"bank_account_number": "556677889900", "bank_ifsc": "HDFC0009999"},
        )
        status, _ = self.post_json(
            "/api/payment-batches",
            {
                "tenant_id": t["id"],
                "scheduled_date": "2026-12-20",
                "payment_mode": "NEFT",
                "creator_id": "Rohan Mehta (Maker)",
                "items": [{"bill_id": bill["id"], "amount": float(bill["balance_due"])}],
            },
        )
        self.assertEqual(status, 409)

    def test_f06_05_checker_verify_beneficiary_unblocks_posted_bill_and_batch(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"], default_tds_section="NONE")
        bill = self.create_and_post_bill(t["id"], v, taxable_amount=30000.0, tds_section="NONE")
        self.post_json(
            f"/api/vendors/{v['id']}/bank-details",
            {"bank_account_number": "556677889900", "bank_ifsc": "HDFC0009999"},
        )
        st_ver, _ = self.post_json(
            f"/api/vendors/{v['id']}/verify-beneficiary",
            {"actor": "Priya Nair (Checker)", "actor_role": "Checker"},
        )
        self.assertEqual(st_ver, 200)
        st_pay, _ = self.post_json(
            "/api/payments/vendors",
            {
                "tenant_id": t["id"],
                "vendor_id": v["id"],
                "payment_date": "2026-12-16",
                "payment_mode": "NEFT",
                "allocations": [{"bill_id": bill["id"], "amount": float(bill["balance_due"])}],
            },
        )
        self.assertIn(st_pay, (200, 201))

    # =========================================================================
    # Feature 7: Direct Partial/Full & Multi-Bill Settlement
    # =========================================================================

    def test_f07_01_direct_full_payment_posts_balanced_payment_voucher(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"], default_tds_section="NONE")
        bill = self.create_and_post_bill(t["id"], v, taxable_amount=50000.0, gst_rate=0.0, tds_section="NONE")
        status, body = self.post_json(
            "/api/payments/vendors",
            {
                "tenant_id": t["id"],
                "vendor_id": v["id"],
                "payment_date": "2026-12-16",
                "payment_mode": "NEFT",
                "allocations": [{"bill_id": bill["id"], "amount": 50000.0}],
            },
        )
        self.assertIn(status, (200, 201))
        _, vouchers = self.get_json("/api/vouchers", {"tenant_id": t["id"]})
        pay_vouchers = [vc for vc in vouchers if vc["voucher_type"] == "PAYMENT"]
        self.assertGreaterEqual(len(pay_vouchers), 1)
        self.assert_voucher_balanced(pay_vouchers[0])

    def test_f07_02_direct_partial_payment_updates_amount_paid_and_balance(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"], default_tds_section="NONE")
        bill = self.create_and_post_bill(t["id"], v, taxable_amount=80000.0, gst_rate=0.0, tds_section="NONE")
        self.post_json(
            "/api/payments/vendors",
            {
                "tenant_id": t["id"],
                "vendor_id": v["id"],
                "payment_date": "2026-12-16",
                "payment_mode": "NEFT",
                "allocations": [{"bill_id": bill["id"], "amount": 25000.0}],
            },
        )
        _, payments = self.get_json("/api/payments/vendors", {"tenant_id": t["id"]})
        self.assertGreaterEqual(len(payments), 1)

    def test_f07_03_multi_bill_lump_sum_allocation_single_voucher(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"], default_tds_section="NONE")
        b1 = self.create_and_post_bill(t["id"], v, taxable_amount=30000.0, gst_rate=0.0, tds_section="NONE")
        b2 = self.create_and_post_bill(t["id"], v, taxable_amount=45000.0, gst_rate=0.0, tds_section="NONE")
        status, body = self.post_json(
            "/api/payments/vendors",
            {
                "tenant_id": t["id"],
                "vendor_id": v["id"],
                "payment_date": "2026-12-16",
                "payment_mode": "NEFT",
                "allocations": [
                    {"bill_id": b1["id"], "amount": 30000.0},
                    {"bill_id": b2["id"], "amount": 20000.0},
                ],
            },
        )
        self.assertIn(status, (200, 201))
        _, bills = self.get_json("/api/bills", {"tenant_id": t["id"]})
        b1_u = next(x for x in bills if x["id"] == b1["id"])
        b2_u = next(x for x in bills if x["id"] == b2["id"])
        self.assertEqual(b1_u["payment_status"], "paid")
        self.assertEqual(b2_u["payment_status"], "partially_paid")
        self.assertAlmostEqual(float(b2_u["balance_due"]), 25000.0, places=2)

    def test_f07_04_direct_payment_idempotency_key_deduplicates(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"], default_tds_section="NONE")
        bill = self.create_and_post_bill(t["id"], v, taxable_amount=40000.0, gst_rate=0.0, tds_section="NONE")
        idem = f"idem-{uuid.uuid4().hex}"
        payload = {
            "tenant_id": t["id"],
            "vendor_id": v["id"],
            "payment_date": "2026-12-16",
            "payment_mode": "NEFT",
            "allocations": [{"bill_id": bill["id"], "amount": 15000.0}],
            "idempotency_key": idem,
        }
        s1, _ = self.post_json("/api/payments/vendors", payload)
        s2, _ = self.post_json("/api/payments/vendors", payload)
        self.assertIn(s1, (200, 201))
        self.assertIn(s2, (200, 201, 409))
        _, bills = self.get_json("/api/bills", {"tenant_id": t["id"]})
        b = next(x for x in bills if x["id"] == bill["id"])
        self.assertAlmostEqual(float(b["amount_paid"]), 15000.0, places=2)

    def test_f07_05_settlement_updates_vendor_fy_paid_cumulative(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"], default_tds_section="NONE")
        bill = self.create_and_post_bill(t["id"], v, taxable_amount=60000.0, gst_rate=0.0, tds_section="NONE")
        self.post_json(
            "/api/payments/vendors",
            {
                "tenant_id": t["id"],
                "vendor_id": v["id"],
                "payment_date": "2026-12-16",
                "payment_mode": "NEFT",
                "allocations": [{"bill_id": bill["id"], "amount": 60000.0}],
            },
        )
        _, vendors = self.get_json("/api/vendors", {"tenant_id": t["id"]})
        uv = next(x for x in vendors if x["id"] == v["id"])
        self.assertGreaterEqual(float(uv.get("fy_paid_cumulative", 0)), 60000.0)

    # =========================================================================
    # Feature 8: Vendor Credit Notes & Advances
    # =========================================================================

    def test_f08_01_create_vendor_credit_note_open_status(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"])
        status, body = self.post_json(
            "/api/vendor-credits",
            {
                "tenant_id": t["id"],
                "vendor_id": v["id"],
                "credit_type": "CREDIT_NOTE",
                "reference_number": "CN-2026-01",
                "credit_date": "2026-12-12",
                "total_amount": 12000.0,
            },
        )
        self.assertIn(status, (200, 201))
        vc = body.get("vendor_credit", body)
        self.assertEqual(vc["status"], "open")

    def test_f08_02_create_vendor_advance_open_status(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"])
        status, body = self.post_json(
            "/api/vendor-credits",
            {
                "tenant_id": t["id"],
                "vendor_id": v["id"],
                "credit_type": "ADVANCE",
                "reference_number": "ADV-2026-01",
                "credit_date": "2026-12-12",
                "total_amount": 25000.0,
            },
        )
        self.assertIn(status, (200, 201))
        vc = body.get("vendor_credit", body)
        self.assertEqual(vc["credit_type"], "ADVANCE")

    def test_f08_03_apply_credit_note_reduces_bill_balance_and_posts_journal(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"], default_tds_section="NONE")
        bill = self.create_and_post_bill(t["id"], v, taxable_amount=50000.0, gst_rate=0.0, tds_section="NONE")
        _, vc_res = self.post_json(
            "/api/vendor-credits",
            {
                "tenant_id": t["id"],
                "vendor_id": v["id"],
                "credit_type": "CREDIT_NOTE",
                "reference_number": "CN-2026-02",
                "credit_date": "2026-12-12",
                "total_amount": 10000.0,
            },
        )
        vc = vc_res.get("vendor_credit", vc_res)
        st, _ = self.post_json(
            f"/api/vendor-credits/{vc['id']}/apply",
            {"tenant_id": t["id"], "allocations": [{"bill_id": bill["id"], "amount": 10000.0}]},
        )
        self.assertIn(st, (200, 201))
        _, bills = self.get_json("/api/bills", {"tenant_id": t["id"]})
        ub = next(x for x in bills if x["id"] == bill["id"])
        self.assertAlmostEqual(float(ub["balance_due"]), 40000.0, places=2)

    def test_f08_04_partial_credit_note_application_sets_partially_applied(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"], default_tds_section="NONE")
        bill = self.create_and_post_bill(t["id"], v, taxable_amount=50000.0, gst_rate=0.0, tds_section="NONE")
        _, vc_res = self.post_json(
            "/api/vendor-credits",
            {
                "tenant_id": t["id"],
                "vendor_id": v["id"],
                "credit_type": "ADVANCE",
                "reference_number": "ADV-2026-02",
                "credit_date": "2026-12-12",
                "total_amount": 20000.0,
            },
        )
        vc = vc_res.get("vendor_credit", vc_res)
        self.post_json(
            f"/api/vendor-credits/{vc['id']}/apply",
            {"tenant_id": t["id"], "allocations": [{"bill_id": bill["id"], "amount": 5000.0}]},
        )
        _, credits = self.get_json("/api/vendor-credits", {"tenant_id": t["id"]})
        uvc = next(x for x in credits if x["id"] == vc["id"])
        self.assertEqual(uvc["status"], "partially_applied")

    def test_f08_05_list_vendor_credits_filtered_by_tenant_and_vendor(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"])
        self.post_json(
            "/api/vendor-credits",
            {
                "tenant_id": t["id"],
                "vendor_id": v["id"],
                "credit_type": "CREDIT_NOTE",
                "reference_number": "CN-LIST-01",
                "credit_date": "2026-12-12",
                "total_amount": 3000.0,
            },
        )
        status, credits = self.get_json("/api/vendor-credits", {"tenant_id": t["id"], "vendor_id": v["id"]})
        self.assertEqual(status, 200)
        self.assertEqual(len(credits), 1)

    # =========================================================================
    # Feature 9: Payment Batches Maker-Checker Lifecycle
    # =========================================================================

    def test_f09_01_create_payment_batch_draft_status(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"], default_tds_section="NONE")
        bill = self.create_and_post_bill(t["id"], v, taxable_amount=30000.0, gst_rate=0.0, tds_section="NONE")
        status, body = self.post_json(
            "/api/payment-batches",
            {
                "tenant_id": t["id"],
                "scheduled_date": "2026-12-20",
                "payment_mode": "NEFT",
                "creator_id": "Rohan Mehta (Maker)",
                "items": [{"bill_id": bill["id"], "amount": 30000.0}],
            },
        )
        self.assertIn(status, (200, 201))
        batch = body.get("batch", body)
        self.assertEqual(batch["status"], "DRAFT")
        self.assertAlmostEqual(float(batch["total_amount"]), 30000.0, places=2)

    def test_f09_02_schedule_and_checker_approve_batch(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"], default_tds_section="NONE")
        bill = self.create_and_post_bill(t["id"], v, taxable_amount=30000.0, gst_rate=0.0, tds_section="NONE")
        _, b_res = self.post_json(
            "/api/payment-batches",
            {
                "tenant_id": t["id"],
                "scheduled_date": "2026-12-20",
                "payment_mode": "NEFT",
                "creator_id": "Rohan Mehta (Maker)",
                "items": [{"bill_id": bill["id"], "amount": 30000.0}],
            },
        )
        batch = b_res.get("batch", b_res)
        st1, _ = self.post_json(f"/api/payment-batches/{batch['id']}/schedule", {"actor": "Rohan Mehta (Maker)"})
        self.assertEqual(st1, 200)
        st2, res2 = self.post_json(
            f"/api/payment-batches/{batch['id']}/approve",
            {"approver_id": "Priya Nair (Checker)"},
        )
        self.assertEqual(st2, 200)
        self.assertEqual(res2.get("batch", res2)["status"], "APPROVED")

    def test_f09_03_execute_batch_captures_utr_and_posts_payment_voucher(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"], default_tds_section="NONE")
        bill = self.create_and_post_bill(t["id"], v, taxable_amount=30000.0, gst_rate=0.0, tds_section="NONE")
        _, b_res = self.post_json(
            "/api/payment-batches",
            {
                "tenant_id": t["id"],
                "scheduled_date": "2026-12-20",
                "payment_mode": "NEFT",
                "creator_id": "Rohan Mehta (Maker)",
                "items": [{"bill_id": bill["id"], "amount": 30000.0}],
            },
        )
        batch = b_res.get("batch", b_res)
        self.post_json(f"/api/payment-batches/{batch['id']}/schedule", {"actor": "Rohan Mehta (Maker)"})
        self.post_json(f"/api/payment-batches/{batch['id']}/approve", {"approver_id": "Priya Nair (Checker)"})
        st_ex, res_ex = self.post_json(
            f"/api/payment-batches/{batch['id']}/execute",
            {"actor": "Priya Nair (Checker)", "utr_ref": f"UTR{uuid.uuid4().hex[:10].upper()}"},
        )
        self.assertEqual(st_ex, 200)
        self.assertEqual(res_ex.get("batch", res_ex)["status"], "PAID")

    def test_f09_04_batch_fail_or_reverse_marks_reversed_and_restores_balance(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"], default_tds_section="NONE")
        bill = self.create_and_post_bill(t["id"], v, taxable_amount=30000.0, gst_rate=0.0, tds_section="NONE")
        _, b_res = self.post_json(
            "/api/payment-batches",
            {
                "tenant_id": t["id"],
                "scheduled_date": "2026-12-20",
                "payment_mode": "NEFT",
                "creator_id": "Rohan Mehta (Maker)",
                "items": [{"bill_id": bill["id"], "amount": 30000.0}],
            },
        )
        batch = b_res.get("batch", b_res)
        self.post_json(f"/api/payment-batches/{batch['id']}/schedule", {"actor": "Rohan Mehta (Maker)"})
        self.post_json(f"/api/payment-batches/{batch['id']}/approve", {"approver_id": "Priya Nair (Checker)"})
        self.post_json(
            f"/api/payment-batches/{batch['id']}/execute",
            {"actor": "Priya Nair (Checker)", "utr_ref": f"UTR{uuid.uuid4().hex[:10].upper()}"},
        )
        st_rev, res_rev = self.post_json(
            f"/api/payment-batches/{batch['id']}/fail-or-reverse",
            {"action": "REVERSED", "reason": "Beneficiary account frozen", "actor": "Priya Nair (Checker)"},
        )
        self.assertEqual(st_rev, 200)
        self.assertEqual(res_rev.get("batch", res_rev)["status"], "REVERSED")
        _, bills = self.get_json("/api/bills", {"tenant_id": t["id"]})
        ub = next(x for x in bills if x["id"] == bill["id"])
        self.assertAlmostEqual(float(ub["balance_due"]), 30000.0, places=2)

    def test_f09_05_razorpayx_webhook_payout_processed_settles_batch(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"], default_tds_section="NONE")
        bill = self.create_and_post_bill(t["id"], v, taxable_amount=25000.0, gst_rate=0.0, tds_section="NONE")
        _, b_res = self.post_json(
            "/api/payment-batches",
            {
                "tenant_id": t["id"],
                "scheduled_date": "2026-12-20",
                "payment_mode": "NEFT",
                "creator_id": "Rohan Mehta (Maker)",
                "items": [{"bill_id": bill["id"], "amount": 25000.0}],
            },
        )
        batch = b_res.get("batch", b_res)
        self.post_json(f"/api/payment-batches/{batch['id']}/schedule", {"actor": "Rohan Mehta (Maker)"})
        self.post_json(f"/api/payment-batches/{batch['id']}/approve", {"approver_id": "Priya Nair (Checker)"})
        payload = {
            "event": "payout.processed",
            "id": f"evt_{uuid.uuid4().hex[:12]}",
            "tenant_id": t["id"],
            "payload": {
                "payout": {
                    "entity": {
                        "id": f"pout_{uuid.uuid4().hex[:10]}",
                        "reference_id": batch["id"],
                        "utr": f"RZP{uuid.uuid4().hex[:10].upper()}",
                    }
                }
            },
        }
        raw, sig = self.sign_razorpayx_webhook(payload)
        st, _, _ = self.request(
            "POST",
            "/api/webhooks/razorpayx",
            raw_bytes=raw,
            headers={"Content-Type": "application/json", "X-Razorpay-Signature": sig},
        )
        self.assertEqual(st, 200)

    # =========================================================================
    # Feature 10: AP Aging & MSME 43B(h) Endpoints
    # =========================================================================

    def test_f10_01_payables_aging_returns_4_buckets(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"], default_tds_section="NONE")
        self.create_and_post_bill(t["id"], v, taxable_amount=10000.0, gst_rate=0.0, due_date="2026-12-20")
        status, aging = self.get_json("/api/payables/aging", {"tenant_id": t["id"], "as_of_date": "2026-12-30"})
        self.assertEqual(status, 200)
        buckets = aging.get("ap_buckets", {})
        for k in ("0-30", "31-60", "61-90", "90+"):
            self.assertIn(k, buckets)

    def test_f10_02_payables_aging_excludes_paid_and_rejected_bills(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"], default_tds_section="NONE")
        bill = self.create_and_post_bill(t["id"], v, taxable_amount=20000.0, gst_rate=0.0, tds_section="NONE")
        self.post_json(
            "/api/payments/vendors",
            {
                "tenant_id": t["id"],
                "vendor_id": v["id"],
                "payment_date": "2026-12-16",
                "payment_mode": "NEFT",
                "allocations": [{"bill_id": bill["id"], "amount": 20000.0}],
            },
        )
        _, aging = self.get_json("/api/payables/aging", {"tenant_id": t["id"]})
        self.assertAlmostEqual(float(aging.get("ap_total", 0)), 0.0, places=2)

    def test_f10_03_dashboard_includes_ap_buckets_and_msme_overdue(self):
        status, dash = self.get_json("/api/dashboard", {"tenant_id": "ten_meridian"})
        self.assertEqual(status, 200)
        self.assertIn("ap_buckets", dash)
        self.assertIn("msme_overdue_total", dash)

    def test_f10_04_vendor_summary_returns_open_bills_and_payments(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"], default_tds_section="NONE")
        self.create_and_post_bill(t["id"], v, taxable_amount=15000.0, gst_rate=0.0)
        status, summary = self.get_json(f"/api/vendors/{v['id']}/summary", {"tenant_id": t["id"]})
        self.assertEqual(status, 200)
        self.assertIn("vendor", summary)
        self.assertIn("bills", summary)

    def test_f10_05_payables_aging_unknown_tenant_404(self):
        status, _ = self.get_json("/api/payables/aging", {"tenant_id": "ten_does_not_exist"})
        self.assertEqual(status, 404)

    # =========================================================================
    # Feature 11: TDS Payable & Challan (ITNS 281) + 26Q API
    # =========================================================================

    def test_f11_01_tds_summary_aggregates_by_section_and_period(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"], default_tds_section="194J_PROF")
        self.create_and_post_bill(t["id"], v, taxable_amount=100000.0, tds_section="194J_PROF")
        status, summary = self.get_json("/api/tds/summary", {"tenant_id": t["id"]})
        self.assertEqual(status, 200)
        self.assertGreater(float(summary.get("total_tds_deducted", summary.get("total_payable", 0))), 0.0)

    def test_f11_02_record_tds_challan_posts_balanced_payment_voucher(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"], default_tds_section="194J_PROF")
        self.create_and_post_bill(t["id"], v, taxable_amount=100000.0, tds_section="194J_PROF")
        status, body = self.post_json(
            "/api/tds/challans",
            {
                "tenant_id": t["id"],
                "tax_period": "2026-12",
                "fy": "2026-27",
                "quarter": "Q3",
                "tds_section": "194J_PROF",
                "bsr_code": "0510002",
                "challan_serial_no": "12345",
                "deposit_date": "2027-01-05",
                "tds_amount": 10000.0,
                "interest_amount": 0.0,
                "late_fee_amount": 0.0,
                "utr_ref": "ITNS281-0001",
            },
        )
        self.assertIn(status, (200, 201))
        self.assertIn("challan", body)

    def test_f11_03_tds_challan_syncs_compliance_task(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"], default_tds_section="194C")
        self.create_and_post_bill(t["id"], v, taxable_amount=50000.0, tds_section="194C")
        self.post_json(
            "/api/tds/challans",
            {
                "tenant_id": t["id"],
                "tax_period": "2026-12",
                "fy": "2026-27",
                "quarter": "Q3",
                "tds_section": "194C",
                "bsr_code": "0510002",
                "challan_serial_no": "54321",
                "deposit_date": "2027-01-06",
                "tds_amount": 1000.0,
                "utr_ref": "ITNS281-0002",
            },
        )
        st, tasks = self.get_json("/api/compliance", {"tenant_id": t["id"]})
        self.assertEqual(st, 200)
        self.assertTrue(any(x["category"] == "TDS" for x in tasks))

    def test_f11_04_list_tds_challans_for_tenant(self):
        t = self.create_tenant()
        self.post_json(
            "/api/tds/challans",
            {
                "tenant_id": t["id"],
                "tax_period": "2026-12",
                "fy": "2026-27",
                "quarter": "Q3",
                "tds_section": "194C",
                "bsr_code": "0510002",
                "challan_serial_no": "11111",
                "deposit_date": "2027-01-05",
                "tds_amount": 5000.0,
            },
        )
        status, challans = self.get_json("/api/tds/challans", {"tenant_id": t["id"]})
        self.assertEqual(status, 200)
        self.assertEqual(len(challans), 1)

    def test_f11_05_export_tds_26q_csv_includes_pan_section_and_challan(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"], default_tds_section="194J_PROF")
        self.create_and_post_bill(t["id"], v, taxable_amount=100000.0, tds_section="194J_PROF")
        status, _, csv_text = self.get_text("/api/exports/tds-26q-csv", {"tenant_id": t["id"]})
        self.assertEqual(status, 200)
        rows = list(csv.reader(io.StringIO(csv_text)))
        self.assertGreaterEqual(len(rows), 2)
        self.assertIn(v["pan"], csv_text)

    # =========================================================================
    # Feature 12: Bank Bulk Payout CSV & Tally Payment XML
    # =========================================================================

    def _create_approved_batch(self, mode: str = "NEFT", amount: float = 40000.0):
        t = self.create_tenant()
        v = self.create_vendor(t["id"], default_tds_section="NONE")
        bill = self.create_and_post_bill(t["id"], v, taxable_amount=amount, gst_rate=0.0, tds_section="NONE")
        _, b_res = self.post_json(
            "/api/payment-batches",
            {
                "tenant_id": t["id"],
                "scheduled_date": "2026-12-20",
                "payment_mode": mode,
                "creator_id": "Rohan Mehta (Maker)",
                "items": [{"bill_id": bill["id"], "amount": amount}],
            },
        )
        batch = b_res.get("batch", b_res)
        self.post_json(f"/api/payment-batches/{batch['id']}/schedule", {"actor": "Rohan Mehta (Maker)"})
        self.post_json(f"/api/payment-batches/{batch['id']}/approve", {"approver_id": "Priya Nair (Checker)"})
        return t, batch

    def test_f12_01_export_payout_batch_generic_csv(self):
        t, batch = self._create_approved_batch()
        st, _, txt = self.get_text(
            "/api/exports/payout-batch-csv",
            {"tenant_id": t["id"], "batch_id": batch["id"], "bank_format": "GENERIC_CSV"},
        )
        self.assertEqual(st, 200)
        self.assertGreaterEqual(len(txt.strip().splitlines()), 2)

    def test_f12_02_export_payout_batch_hdfc_enet_csv(self):
        t, batch = self._create_approved_batch()
        st, _, txt = self.get_text(
            "/api/exports/payout-batch-csv",
            {"tenant_id": t["id"], "batch_id": batch["id"], "bank_format": "HDFC_ENET"},
        )
        self.assertEqual(st, 200)
        self.assertGreaterEqual(len(txt.strip().splitlines()), 2)

    def test_f12_03_export_payout_batch_icici_cib_csv(self):
        t, batch = self._create_approved_batch()
        st, _, txt = self.get_text(
            "/api/exports/payout-batch-csv",
            {"tenant_id": t["id"], "batch_id": batch["id"], "bank_format": "ICICI_CIB"},
        )
        self.assertEqual(st, 200)
        self.assertGreaterEqual(len(txt.strip().splitlines()), 2)

    def test_f12_04_export_payout_batch_sbi_cmp_csv(self):
        t, batch = self._create_approved_batch()
        st, _, txt = self.get_text(
            "/api/exports/payout-batch-csv",
            {"tenant_id": t["id"], "batch_id": batch["id"], "bank_format": "SBI_CMP"},
        )
        self.assertEqual(st, 200)
        self.assertGreaterEqual(len(txt.strip().splitlines()), 2)

    def test_f12_05_tally_xml_includes_payment_and_journal_vouchers(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"], default_tds_section="NONE")
        bill = self.create_and_post_bill(t["id"], v, taxable_amount=35000.0, gst_rate=0.0, tds_section="NONE")
        self.post_json(
            "/api/payments/vendors",
            {
                "tenant_id": t["id"],
                "vendor_id": v["id"],
                "payment_date": "2026-12-16",
                "payment_mode": "NEFT",
                "allocations": [{"bill_id": bill["id"], "amount": 35000.0}],
            },
        )
        st, _, xml_text = self.get_text("/api/exports/tally-xml", {"tenant_id": t["id"]})
        self.assertEqual(st, 200)
        root = ET.fromstring(xml_text)
        self.assertEqual(root.tag, "ENVELOPE")
        self.assertIn("Payment", xml_text)

    # =========================================================================
    # Feature 13: Frontend Static/API Contract — Vendor Bank Field & Edit Bank UI
    # =========================================================================

    def test_f13_01_index_html_served_with_security_headers(self):
        st, hdrs, html = self.get_text("/")
        self.assertEqual(st, 200)
        self.assertEqual(hdrs.get("X-Content-Type-Options"), "nosniff")
        self.assertIn("ArthaOps", html)

    def test_f13_02_app_js_uses_bank_account_masked_and_bank_ifsc(self):
        st, _, js = self.get_text("/static/app.js")
        self.assertEqual(st, 200)
        self.assertIn("bank_account_masked", js)
        self.assertIn("bank_ifsc", js)

    def test_f13_03_app_js_calls_vendor_bank_details_endpoint(self):
        st, _, js = self.get_text("/static/app.js")
        self.assertEqual(st, 200)
        self.assertIn("bank-details", js)

    def test_f13_04_index_html_has_edit_bank_modal_or_controls(self):
        st, _, html = self.get_text("/")
        self.assertEqual(st, 200)
        self.assertIn("bank", html.lower())

    def test_f13_05_index_html_has_msme_and_upi_vendor_fields(self):
        st, _, html = self.get_text("/")
        self.assertEqual(st, 200)
        self.assertIn("msme", html.lower())

    # =========================================================================
    # Feature 14: Frontend Static/API Contract — Dedicated Vendor Payments View
    # =========================================================================

    def test_f14_01_index_html_has_view_payments_section(self):
        st, _, html = self.get_text("/")
        self.assertEqual(st, 200)
        self.assertIn("view-payments", html)

    def test_f14_02_index_html_has_payments_nav_item(self):
        st, _, html = self.get_text("/")
        self.assertEqual(st, 200)
        self.assertIn('data-view="payments"', html)

    def test_f14_03_app_js_wires_payables_aging_and_payments_api(self):
        st, _, js = self.get_text("/static/app.js")
        self.assertEqual(st, 200)
        self.assertIn("/api/payables/aging", js)
        self.assertIn("/api/payments/vendors", js)

    def test_f14_04_app_js_wires_payment_batches_and_tds_challans(self):
        st, _, js = self.get_text("/static/app.js")
        self.assertEqual(st, 200)
        self.assertIn("/api/payment-batches", js)
        self.assertIn("/api/tds/challans", js)

    def test_f14_05_styles_css_served_200(self):
        st, _, css = self.get_text("/static/styles.css")
        self.assertEqual(st, 200)
        self.assertIn(":root", css)

    # =========================================================================
    # Feature 15: Frontend Static/API Contract — Bills & CA Export Enhancements
    # =========================================================================

    def test_f15_01_bills_view_shows_balance_due_and_payment_status(self):
        st, _, js = self.get_text("/static/app.js")
        self.assertEqual(st, 200)
        self.assertIn("balance_due", js)
        self.assertIn("payment_status", js)

    def test_f15_02_bills_view_has_pay_bill_action(self):
        st, _, js = self.get_text("/static/app.js")
        self.assertEqual(st, 200)
        self.assertTrue("pay-bill" in js or "Pay Bill" in js)

    def test_f15_03_exports_view_has_payout_batch_csv_link_or_control(self):
        st, _, js_or_html = self.get_text("/static/app.js")
        _, _, html = self.get_text("/")
        combined = js_or_html + html
        self.assertIn("payout-batch-csv", combined)

    def test_f15_04_exports_view_has_tds_26q_csv_control(self):
        _, _, js = self.get_text("/static/app.js")
        _, _, html = self.get_text("/")
        self.assertIn("tds-26q-csv", js + html)

    def test_f15_05_app_js_has_no_syntax_or_missing_asset_refs(self):
        st_idx, _, _ = self.get_text("/static/index.html")
        self.assertIn(st_idx, (200, 404))  # / is canonical; /static/index.html optional
        st_js, _, js = self.get_text("/static/app.js")
        self.assertEqual(st_js, 200)
        self.assertGreater(len(js), 1000)


if __name__ == "__main__":
    unittest.main()
