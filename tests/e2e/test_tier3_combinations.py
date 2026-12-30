"""
Tier 3 E2E Tests: Cross-Feature Pairwise Combinations.

Strictly opaque-box: communicates only via HTTP against the live uvicorn server.
"""

import unittest
import uuid
import xml.etree.ElementTree as ET

from tests.e2e.harness import E2ETestCase


class TestTier3Combinations(E2ETestCase):
    def test_c01_bank_change_block_verify_batch_hdfc_csv_utr_aging_and_tds_challan(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"], default_tds_section="194J_PROF")
        # 100,000 + 18% GST = 118,000; 10% TDS = 10,000; net_payable = 108,000
        bill = self.create_and_post_bill(t["id"], v, taxable_amount=100000.0, gst_rate=18.0, tds_section="194J_PROF")

        # Update bank details -> resets verified & blocks
        self.post_json(
            f"/api/vendors/{v['id']}/bank-details",
            {"bank_account_number": "778899001122", "bank_ifsc": "HDFC0004321"},
        )
        st_blk, _ = self.post_json(
            "/api/payment-batches",
            {
                "tenant_id": t["id"],
                "scheduled_date": "2026-12-20",
                "payment_mode": "NEFT",
                "creator_id": "Rohan Mehta (Maker)",
                "items": [{"bill_id": bill["id"], "amount": 108000.0}],
            },
        )
        self.assertEqual(st_blk, 409)

        # Checker verifies beneficiary -> unblocks
        st_ver, _ = self.post_json(
            f"/api/vendors/{v['id']}/verify-beneficiary",
            {"actor": "Priya Nair (Checker)", "actor_role": "Checker"},
        )
        self.assertEqual(st_ver, 200)

        # Create -> Schedule -> Approve batch
        st_b, b_res = self.post_json(
            "/api/payment-batches",
            {
                "tenant_id": t["id"],
                "scheduled_date": "2026-12-20",
                "payment_mode": "NEFT",
                "creator_id": "Rohan Mehta (Maker)",
                "items": [{"bill_id": bill["id"], "amount": 108000.0}],
            },
        )
        self.assertIn(st_b, (200, 201))
        batch = b_res.get("batch", b_res)
        self.post_json(f"/api/payment-batches/{batch['id']}/schedule", {"actor": "Rohan Mehta (Maker)"})
        self.post_json(f"/api/payment-batches/{batch['id']}/approve", {"approver_id": "Priya Nair (Checker)"})

        # Export HDFC_ENET CSV
        st_csv, _, csv_txt = self.get_text(
            "/api/exports/payout-batch-csv",
            {"tenant_id": t["id"], "batch_id": batch["id"], "bank_format": "HDFC_ENET"},
        )
        self.assertEqual(st_csv, 200)
        self.assertIn("108000", csv_txt)

        # Execute batch with UTR
        utr = f"HDFCN{uuid.uuid4().hex[:10].upper()}"
        st_ex, _ = self.post_json(
            f"/api/payment-batches/{batch['id']}/execute",
            {"actor": "Priya Nair (Checker)", "utr_ref": utr},
        )
        self.assertEqual(st_ex, 200)

        # AP aging is now 0
        _, aging = self.get_json("/api/payables/aging", {"tenant_id": t["id"]})
        self.assertAlmostEqual(float(aging.get("ap_total", 0)), 0.0, places=2)

        # Record TDS Challan (ITNS 281) and verify 26Q CSV
        st_ch, _ = self.post_json(
            "/api/tds/challans",
            {
                "tenant_id": t["id"],
                "tax_period": "2026-12",
                "fy": "2026-27",
                "quarter": "Q3",
                "tds_section": "194J_PROF",
                "bsr_code": "0510002",
                "challan_serial_no": "90123",
                "deposit_date": "2027-01-05",
                "tds_amount": 10000.0,
                "utr_ref": "ITNS281-COMB1",
            },
        )
        self.assertIn(st_ch, (200, 201))
        st_26q, _, q_csv = self.get_text("/api/exports/tds-26q-csv", {"tenant_id": t["id"]})
        self.assertEqual(st_26q, 200)
        self.assertIn(v["pan"], q_csv)
        self.assertIn("0510002", q_csv)

    def test_c02_credit_note_plus_partial_payment_plus_206aa_plus_tally_xml(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"], default_tds_section="194C", pan_status="inoperative")
        # 50,000 taxable + 0 GST; 206AA -> 20% TDS = 10,000; net_payable = 40,000
        bill = self.create_and_post_bill(t["id"], v, taxable_amount=50000.0, gst_rate=0.0, tds_section="194C")
        self.assertAlmostEqual(float(bill["tds_rate"]), 20.0, places=2)
        self.assertAlmostEqual(float(bill["net_payable"]), 40000.0, places=2)

        # Apply 10,000 credit note
        _, vc_res = self.post_json(
            "/api/vendor-credits",
            {
                "tenant_id": t["id"],
                "vendor_id": v["id"],
                "credit_type": "CREDIT_NOTE",
                "reference_number": "CN-206AA-01",
                "credit_date": "2026-12-14",
                "total_amount": 10000.0,
            },
        )
        vc = vc_res.get("vendor_credit", vc_res)
        self.post_json(
            f"/api/vendor-credits/{vc['id']}/apply",
            {"tenant_id": t["id"], "allocations": [{"bill_id": bill["id"], "amount": 10000.0}]},
        )

        # Partial direct payment of 15,000 -> remaining balance_due = 15,000
        st_pay, _ = self.post_json(
            "/api/payments/vendors",
            {
                "tenant_id": t["id"],
                "vendor_id": v["id"],
                "payment_date": "2026-12-18",
                "payment_mode": "NEFT",
                "allocations": [{"bill_id": bill["id"], "amount": 15000.0}],
            },
        )
        self.assertIn(st_pay, (200, 201))

        _, bills = self.get_json("/api/bills", {"tenant_id": t["id"]})
        ub = next(x for x in bills if x["id"] == bill["id"])
        self.assertEqual(ub["payment_status"], "partially_paid")
        self.assertAlmostEqual(float(ub["balance_due"]), 15000.0, places=2)

        # TallyPrime XML contains Purchase, Journal, and Payment vouchers
        st_xml, _, xml_text = self.get_text("/api/exports/tally-xml", {"tenant_id": t["id"]})
        self.assertEqual(st_xml, 200)
        root = ET.fromstring(xml_text)
        self.assertEqual(root.tag, "ENVELOPE")
        self.assertIn("Purchase", xml_text)
        self.assertIn("Payment", xml_text)

    def test_c03_batch_execution_reconciles_bank_csv_and_vendor_summary(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"], default_tds_section="NONE")
        bill = self.create_and_post_bill(t["id"], v, taxable_amount=42000.0, gst_rate=0.0, tds_section="NONE")
        _, b_res = self.post_json(
            "/api/payment-batches",
            {
                "tenant_id": t["id"],
                "scheduled_date": "2026-12-20",
                "payment_mode": "NEFT",
                "creator_id": "Rohan Mehta (Maker)",
                "items": [{"bill_id": bill["id"], "amount": 42000.0}],
            },
        )
        batch = b_res.get("batch", b_res)
        self.post_json(f"/api/payment-batches/{batch['id']}/schedule", {"actor": "Rohan Mehta (Maker)"})
        self.post_json(f"/api/payment-batches/{batch['id']}/approve", {"approver_id": "Priya Nair (Checker)"})
        utr = f"UTRCOMB{uuid.uuid4().hex[:6].upper()}"
        self.post_json(
            f"/api/payment-batches/{batch['id']}/execute",
            {"actor": "Priya Nair (Checker)", "utr_ref": utr},
        )

        # Import matching bank statement line
        csv_text = f"txn_date,utr_ref,description,amount,txn_type\n2026-12-20,{utr},NEFT {v['name']},42000.00,DEBIT\n"
        st_imp, _ = self.post_json("/api/bank-transactions/import-csv", {"tenant_id": t["id"], "csv_text": csv_text})
        self.assertIn(st_imp, (200, 201))

        st_sum, summary = self.get_json(f"/api/vendors/{v['id']}/summary", {"tenant_id": t["id"]})
        self.assertEqual(st_sum, 200)
        self.assertAlmostEqual(float(summary.get("open_balance", 0)), 0.0, places=2)

    def test_c04_razorpayx_webhook_reversal_restores_aging_and_posts_reversal(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"], default_tds_section="NONE")
        bill = self.create_and_post_bill(t["id"], v, taxable_amount=33000.0, gst_rate=0.0, tds_section="NONE")
        _, b_res = self.post_json(
            "/api/payment-batches",
            {
                "tenant_id": t["id"],
                "scheduled_date": "2026-12-20",
                "payment_mode": "NEFT",
                "creator_id": "Rohan Mehta (Maker)",
                "items": [{"bill_id": bill["id"], "amount": 33000.0}],
            },
        )
        batch = b_res.get("batch", b_res)
        self.post_json(f"/api/payment-batches/{batch['id']}/schedule", {"actor": "Rohan Mehta (Maker)"})
        self.post_json(f"/api/payment-batches/{batch['id']}/approve", {"approver_id": "Priya Nair (Checker)"})

        # Settle via payout.processed webhook
        pout_id = f"pout_{uuid.uuid4().hex[:10]}"
        p1 = {
            "event": "payout.processed",
            "id": f"evt_{uuid.uuid4().hex[:12]}",
            "tenant_id": t["id"],
            "payload": {"payout": {"entity": {"id": pout_id, "reference_id": batch["id"], "utr": "RZPCOMB123"}}},
        }
        raw1, sig1 = self.sign_razorpayx_webhook(p1)
        self.request("POST", "/api/webhooks/razorpayx", raw_bytes=raw1, headers={"Content-Type": "application/json", "X-Razorpay-Signature": sig1})

        # Reverse via payout.reversed webhook
        p2 = {
            "event": "payout.reversed",
            "id": f"evt_{uuid.uuid4().hex[:12]}",
            "tenant_id": t["id"],
            "payload": {"payout": {"entity": {"id": pout_id, "reference_id": batch["id"], "failure_reason": "IFSC closed"}}},
        }
        raw2, sig2 = self.sign_razorpayx_webhook(p2)
        st_rev, _, _ = self.request("POST", "/api/webhooks/razorpayx", raw_bytes=raw2, headers={"Content-Type": "application/json", "X-Razorpay-Signature": sig2})
        self.assertEqual(st_rev, 200)

        _, aging = self.get_json("/api/payables/aging", {"tenant_id": t["id"]})
        self.assertAlmostEqual(float(aging.get("ap_total", 0)), 33000.0, places=2)

    def test_c05_advance_adjustment_plus_rtgs_settlement_and_audit_trail(self):
        t = self.create_tenant()
        v = self.create_vendor(t["id"], default_tds_section="NONE")
        b1 = self.create_and_post_bill(t["id"], v, taxable_amount=150000.0, gst_rate=0.0, tds_section="NONE")
        b2 = self.create_and_post_bill(t["id"], v, taxable_amount=120000.0, gst_rate=0.0, tds_section="NONE")

        _, adv_res = self.post_json(
            "/api/vendor-credits",
            {
                "tenant_id": t["id"],
                "vendor_id": v["id"],
                "credit_type": "ADVANCE",
                "reference_number": "ADV-RTGS-01",
                "credit_date": "2026-12-05",
                "total_amount": 50000.0,
            },
        )
        adv = adv_res.get("vendor_credit", adv_res)
        self.post_json(
            f"/api/vendor-credits/{adv['id']}/apply",
            {"tenant_id": t["id"], "allocations": [{"bill_id": b1["id"], "amount": 50000.0}]},
        )

        # Remaining b1=100,000 + b2=120,000 = 220,000 >= 200,000 -> RTGS valid
        st_pay, _ = self.post_json(
            "/api/payments/vendors",
            {
                "tenant_id": t["id"],
                "vendor_id": v["id"],
                "payment_date": "2026-12-20",
                "payment_mode": "RTGS",
                "allocations": [
                    {"bill_id": b1["id"], "amount": 100000.0},
                    {"bill_id": b2["id"], "amount": 120000.0},
                ],
            },
        )
        self.assertIn(st_pay, (200, 201))

        st_log, logs = self.get_json("/api/audit-log", {"tenant_id": t["id"]})
        self.assertEqual(st_log, 200)
        self.assertGreaterEqual(len(logs), 3)


if __name__ == "__main__":
    unittest.main()
