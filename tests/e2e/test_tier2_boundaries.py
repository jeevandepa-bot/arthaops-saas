"""
Tier 2 E2E Tests: Boundary, Threshold, Concurrency & Negative Control Cases.

Strictly opaque-box: communicates only via HTTP against the live uvicorn server.
"""

import unittest
import uuid

from tests.e2e.harness import E2ETestCase


class TestTier2Boundaries(E2ETestCase):
    # =========================================================================
    # 1. Overpayment & Invalid Bill State Prevention
    # =========================================================================

    def test_b01_overpayment_exceeding_balance_due_rejected_422(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"], default_tds_section="NONE")
        bill = self.create_and_post_bill(t["id"], v, taxable_amount=50000.0, gst_rate=0.0, tds_section="NONE")
        status, _ = self.post_json(
            "/api/payments/vendors",
            {
                "tenant_id": t["id"],
                "vendor_id": v["id"],
                "payment_date": "2026-12-16",
                "payment_mode": "NEFT",
                "allocations": [{"bill_id": bill["id"], "amount": 50000.05}],
            },
        )
        self.assertEqual(status, 422)

    def test_b02_paying_already_paid_bill_rejected_409_or_422(self):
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
        status, _ = self.post_json(
            "/api/payments/vendors",
            {
                "tenant_id": t["id"],
                "vendor_id": v["id"],
                "payment_date": "2026-12-17",
                "payment_mode": "NEFT",
                "allocations": [{"bill_id": bill["id"], "amount": 100.0}],
            },
        )
        self.assertIn(status, (409, 422))

    def test_b03_paying_unposted_draft_bill_rejected_409(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"], default_tds_section="NONE")
        _, b_res = self.post_json(
            "/api/bills",
            {
                "tenant_id": t["id"],
                "vendor_name": v["name"],
                "vendor_gstin": v["gstin"],
                "invoice_number": f"DRAFT-{uuid.uuid4().hex[:6]}",
                "invoice_date": "2026-12-10",
                "hsn_sac": "998314",
                "description": "Unposted draft",
                "taxable_amount": 15000.0,
                "gst_rate": 0.0,
                "tds_section": "NONE",
            },
        )
        bill = b_res.get("bill", b_res)
        status, _ = self.post_json(
            "/api/payments/vendors",
            {
                "tenant_id": t["id"],
                "vendor_id": v["id"],
                "payment_date": "2026-12-16",
                "payment_mode": "NEFT",
                "allocations": [{"bill_id": bill["id"], "amount": 15000.0}],
            },
        )
        self.assertIn(status, (409, 422))

    # =========================================================================
    # 2. Active-Batch Reservation / Double-Scheduling Prevention
    # =========================================================================

    def test_b04_active_batch_reservation_blocks_double_scheduling_409(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"], default_tds_section="NONE")
        bill = self.create_and_post_bill(t["id"], v, taxable_amount=60000.0, gst_rate=0.0, tds_section="NONE")
        st1, _ = self.post_json(
            "/api/payment-batches",
            {
                "tenant_id": t["id"],
                "scheduled_date": "2026-12-20",
                "payment_mode": "NEFT",
                "creator_id": "Rohan Mehta (Maker)",
                "items": [{"bill_id": bill["id"], "amount": 40000.0}],
            },
        )
        self.assertIn(st1, (200, 201))
        # Only 20,000 remains available_to_schedule; requesting 30,000 must fail with 409
        st2, _ = self.post_json(
            "/api/payment-batches",
            {
                "tenant_id": t["id"],
                "scheduled_date": "2026-12-21",
                "payment_mode": "NEFT",
                "creator_id": "Rohan Mehta (Maker)",
                "items": [{"bill_id": bill["id"], "amount": 30000.0}],
            },
        )
        self.assertIn(st2, (409, 422))

    def test_b05_active_batch_reservation_blocks_direct_payment_exceeding_available(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"], default_tds_section="NONE")
        bill = self.create_and_post_bill(t["id"], v, taxable_amount=50000.0, gst_rate=0.0, tds_section="NONE")
        self.post_json(
            "/api/payment-batches",
            {
                "tenant_id": t["id"],
                "scheduled_date": "2026-12-20",
                "payment_mode": "NEFT",
                "creator_id": "Rohan Mehta (Maker)",
                "items": [{"bill_id": bill["id"], "amount": 50000.0}],
            },
        )
        st, _ = self.post_json(
            "/api/payments/vendors",
            {
                "tenant_id": t["id"],
                "vendor_id": v["id"],
                "payment_date": "2026-12-18",
                "payment_mode": "NEFT",
                "allocations": [{"bill_id": bill["id"], "amount": 10000.0}],
            },
        )
        self.assertIn(st, (409, 422))

    # =========================================================================
    # 3. RBI Payment Rail Boundary Limits
    # =========================================================================

    def test_b06_rtgs_below_2_lakhs_rejected_422(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"], default_tds_section="NONE")
        bill = self.create_and_post_bill(t["id"], v, taxable_amount=199999.99, gst_rate=0.0, tds_section="NONE")
        status, _ = self.post_json(
            "/api/payments/vendors",
            {
                "tenant_id": t["id"],
                "vendor_id": v["id"],
                "payment_date": "2026-12-18",
                "payment_mode": "RTGS",
                "allocations": [{"bill_id": bill["id"], "amount": 199999.99}],
            },
        )
        self.assertEqual(status, 422)

    def test_b07_imps_above_5_lakhs_rejected_422(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"], default_tds_section="NONE")
        bill = self.create_and_post_bill(t["id"], v, taxable_amount=500001.00, gst_rate=0.0, tds_section="NONE")
        status, _ = self.post_json(
            "/api/payments/vendors",
            {
                "tenant_id": t["id"],
                "vendor_id": v["id"],
                "payment_date": "2026-12-18",
                "payment_mode": "IMPS",
                "allocations": [{"bill_id": bill["id"], "amount": 500001.00}],
            },
        )
        self.assertEqual(status, 422)

    def test_b08_upi_above_1_lakh_rejected_422(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"], default_tds_section="NONE", upi_vpa="supplier@icici")
        bill = self.create_and_post_bill(t["id"], v, taxable_amount=100001.00, gst_rate=0.0, tds_section="NONE")
        status, _ = self.post_json(
            "/api/payments/vendors",
            {
                "tenant_id": t["id"],
                "vendor_id": v["id"],
                "payment_date": "2026-12-18",
                "payment_mode": "UPI",
                "allocations": [{"bill_id": bill["id"], "amount": 100001.00}],
            },
        )
        self.assertEqual(status, 422)

    def test_b09_upi_without_vpa_rejected_422(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"], default_tds_section="NONE")
        bill = self.create_and_post_bill(t["id"], v, taxable_amount=25000.00, gst_rate=0.0, tds_section="NONE")
        status, _ = self.post_json(
            "/api/payments/vendors",
            {
                "tenant_id": t["id"],
                "vendor_id": v["id"],
                "payment_date": "2026-12-18",
                "payment_mode": "UPI",
                "allocations": [{"bill_id": bill["id"], "amount": 25000.00}],
            },
        )
        self.assertEqual(status, 422)

    # =========================================================================
    # 4. Maker-Checker Self-Approval & Beneficiary Gate Boundaries
    # =========================================================================

    def test_b10_maker_cannot_self_approve_payment_batch_403_or_409(self):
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
        status, _ = self.post_json(
            f"/api/payment-batches/{batch['id']}/approve",
            {"approver_id": "Rohan Mehta (Maker)"},
        )
        self.assertIn(status, (403, 409))

    def test_b11_unapproved_batch_payout_csv_export_rejected_409(self):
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
        status, _, _ = self.get_text(
            "/api/exports/payout-batch-csv",
            {"tenant_id": t["id"], "batch_id": batch["id"], "bank_format": "HDFC_ENET"},
        )
        self.assertEqual(status, 409)

    # =========================================================================
    # 5. Section 206AA & MSME 43B(h) Boundaries
    # =========================================================================

    def test_b12_sec_206aa_on_194q_escalates_to_5_percent(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"], default_tds_section="194Q", pan_status="missing")
        bill = self.create_and_post_bill(t["id"], v, taxable_amount=6000000.0, tds_section="194Q")
        self.assertAlmostEqual(float(bill["tds_rate"]), 5.0, places=2)

    def test_b13_msme_45_day_cap_and_fy_end_boundary(self):
        t = self.create_tenant()
        v = self.create_vendor(
            t["id"],
            msme_udyam_number="UDYAM-KA-01-0011223",
            msme_category="Micro",
            msme_activity="Manufacturing",
            msme_credit_days=45,
        )
        bill = self.create_and_post_bill(
            t["id"],
            v,
            taxable_amount=75000.0,
            gst_rate=18.0,
            invoice_date="2027-02-10",
            acceptance_date="2027-02-10",
            due_date="2027-03-27",
        )
        self.assertEqual(bill.get("msme_due_date"), "2027-03-27")
        status, aging = self.get_json(
            "/api/payables/aging",
            {"tenant_id": t["id"], "as_of_date": "2027-03-31"},
        )
        self.assertEqual(status, 200)
        self.assertGreater(float(aging.get("msme_overdue_total", 0)), 0.0)

    # =========================================================================
    # 6. Failed Payout Rollback & Credit/Challan Boundaries
    # =========================================================================

    def test_b14_failed_pre_settlement_payout_releases_batch_lock(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"], default_tds_section="NONE")
        bill = self.create_and_post_bill(t["id"], v, taxable_amount=40000.0, gst_rate=0.0, tds_section="NONE")
        _, b_res = self.post_json(
            "/api/payment-batches",
            {
                "tenant_id": t["id"],
                "scheduled_date": "2026-12-20",
                "payment_mode": "NEFT",
                "creator_id": "Rohan Mehta (Maker)",
                "items": [{"bill_id": bill["id"], "amount": 40000.0}],
            },
        )
        batch = b_res.get("batch", b_res)
        self.post_json(f"/api/payment-batches/{batch['id']}/schedule", {"actor": "Rohan Mehta (Maker)"})
        self.post_json(f"/api/payment-batches/{batch['id']}/approve", {"approver_id": "Priya Nair (Checker)"})
        st_fail, res_fail = self.post_json(
            f"/api/payment-batches/{batch['id']}/fail-or-reverse",
            {"action": "FAILED", "reason": "NPCI timeout", "actor": "Priya Nair (Checker)"},
        )
        self.assertEqual(st_fail, 200)
        self.assertEqual(res_fail.get("batch", res_fail)["status"], "FAILED")
        # Now bill should be schedulable again
        st_re, _ = self.post_json(
            "/api/payment-batches",
            {
                "tenant_id": t["id"],
                "scheduled_date": "2026-12-21",
                "payment_mode": "NEFT",
                "creator_id": "Rohan Mehta (Maker)",
                "items": [{"bill_id": bill["id"], "amount": 40000.0}],
            },
        )
        self.assertIn(st_re, (200, 201))

    def test_b15_credit_note_over_application_rejected_422(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"], default_tds_section="NONE")
        bill = self.create_and_post_bill(t["id"], v, taxable_amount=50000.0, gst_rate=0.0, tds_section="NONE")
        _, vc_res = self.post_json(
            "/api/vendor-credits",
            {
                "tenant_id": t["id"],
                "vendor_id": v["id"],
                "credit_type": "CREDIT_NOTE",
                "reference_number": "CN-OVER-01",
                "credit_date": "2026-12-12",
                "total_amount": 5000.0,
            },
        )
        vc = vc_res.get("vendor_credit", vc_res)
        status, _ = self.post_json(
            f"/api/vendor-credits/{vc['id']}/apply",
            {"tenant_id": t["id"], "allocations": [{"bill_id": bill["id"], "amount": 6000.0}]},
        )
        self.assertEqual(status, 422)

    def test_b16_tds_challan_invalid_bsr_or_serial_rejected_422(self):
        t = self.create_tenant()
        status, _ = self.post_json(
            "/api/tds/challans",
            {
                "tenant_id": t["id"],
                "tax_period": "2026-12",
                "fy": "2026-27",
                "quarter": "Q3",
                "tds_section": "194C",
                "bsr_code": "123",  # Must be 7 digits
                "challan_serial_no": "12",  # Must be 5 digits
                "deposit_date": "2027-01-05",
                "tds_amount": 1000.0,
            },
        )
        self.assertEqual(status, 422)

    def test_b17_cross_vendor_allocation_rejected_422(self):
        t = self.create_tenant()
        v1 = self.create_vendor(t["id"], default_tds_section="NONE")
        v2 = self.create_vendor(t["id"], default_tds_section="NONE")
        bill_v2 = self.create_and_post_bill(t["id"], v2, taxable_amount=25000.0, gst_rate=0.0, tds_section="NONE")
        status, _ = self.post_json(
            "/api/payments/vendors",
            {
                "tenant_id": t["id"],
                "vendor_id": v1["id"],
                "payment_date": "2026-12-18",
                "payment_mode": "NEFT",
                "allocations": [{"bill_id": bill_v2["id"], "amount": 25000.0}],
            },
        )
        self.assertEqual(status, 422)


if __name__ == "__main__":
    unittest.main()
