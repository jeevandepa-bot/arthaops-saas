"""
Comprehensive M2 API integration test suite for ArthaOps Vendor Payments Management.
Covers:
1. Vendor MSME/PAN/IFSC/Udyam/UPI validation & posted-bill BENEFICIARY_CHANGED hard gate
2. Bills acceptance_date, Sec 206AA 20% TDS, MSME 43B(h) due dates, fy_paid_cumulative on post/reverse
3. Direct & multi-bill AP settlement, active-batch reservation, overpayment & idempotency
4. Vendor credits & advances (PAYMENT/JOURNAL vouchers + /apply)
5. Payment batches Maker-Checker lifecycle, UTR uniqueness, bank recon auto-match, confirm-match partial payment
6. RazorpayX webhook (payout.processed, payout.failed, payout.reversed)
7. AP Aging, Dashboard ap_buckets/msme_overdue_total, TDS summary & ITNS 281 challan
8. Bank payout CSV (4 formats), Form 26Q CSV, and TallyPrime XML voucher_type filtering
"""

import hashlib
import hmac
import json
import os
import socket
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

_TMP_DIR = tempfile.TemporaryDirectory(prefix="arthaops_m2_test_")
_TEST_DB = os.path.join(_TMP_DIR.name, "test_arthaops_m2.db")
os.environ["ARTHAOPS_DB_PATH"] = _TEST_DB
os.environ["RAZORPAYX_WEBHOOK_SECRET"] = "test_m2_rzpx_secret"

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import uvicorn
from backend.rules import compute_gstin_checksum
from backend.main import app


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _make_gstin(state: str = "29", pan: str = "AABCT1234K", entity: str = "1") -> str:
    prefix = f"{state}{pan}{entity}Z"
    return prefix + compute_gstin_checksum(prefix)


class VendorPaymentsM2Tests(unittest.TestCase):
    server = None
    thread = None
    base_url = ""

    @classmethod
    def setUpClass(cls):
        port = _find_free_port()
        cls.base_url = f"http://127.0.0.1:{port}"
        config = uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning")
        cls.server = uvicorn.Server(config)
        cls.thread = threading.Thread(target=cls.server.run, daemon=True)
        cls.thread.start()
        for _ in range(50):
            try:
                urllib.request.urlopen(f"{cls.base_url}/api/health", timeout=1)
                break
            except Exception:
                time.sleep(0.1)
        else:
            raise RuntimeError("Test uvicorn server did not start in time.")

    @classmethod
    def tearDownClass(cls):
        if cls.server:
            cls.server.should_exit = True
        if cls.thread:
            cls.thread.join(timeout=5)
        _TMP_DIR.cleanup()

    def _req(self, method: str, path: str, data=None, headers=None):
        hdrs = dict(headers or {})
        body = None
        if data is not None:
            body = json.dumps(data).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(
            f"{self.base_url}{path}",
            data=body,
            headers=hdrs,
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                raw = resp.read()
                ctype = resp.headers.get("Content-Type", "")
                parsed = json.loads(raw.decode("utf-8")) if "application/json" in ctype else raw.decode("utf-8")
                return resp.status, resp.headers, parsed
        except urllib.error.HTTPError as e:
            raw = e.read()
            ctype = e.headers.get("Content-Type", "")
            parsed = json.loads(raw.decode("utf-8")) if "application/json" in ctype else raw.decode("utf-8")
            return e.code, e.headers, parsed

    def _sign_webhook(self, payload_dict: dict) -> tuple[bytes, str]:
        raw = json.dumps(payload_dict).encode("utf-8")
        sig = hmac.new(b"test_m2_rzpx_secret", raw, hashlib.sha256).hexdigest()
        return raw, sig

    def test_01_vendor_msme_pan_ifsc_and_posted_beneficiary_gate(self):
        tid = "ten_meridian"
        vgstin = _make_gstin("27", "AABCM1111A", "1")

        # Invalid IFSC rejected
        st, _, _ = self._req("POST", "/api/vendors", {
            "tenant_id": tid, "name": "Bad IFSC", "gstin": vgstin, "bank_ifsc": "INVALID",
        })
        self.assertEqual(st, 422)

        # Invalid Udyam rejected
        st, _, _ = self._req("POST", "/api/vendors", {
            "tenant_id": tid, "name": "Bad Udyam", "gstin": vgstin,
            "bank_ifsc": "HDFC0000123", "msme_udyam_number": "BAD-UDYAM",
        })
        self.assertEqual(st, 422)

        # Valid MSME vendor with missing PAN status for 206AA
        st, _, vendor = self._req("POST", "/api/vendors", {
            "tenant_id": tid,
            "name": "MicroTech Precision Pvt Ltd",
            "gstin": vgstin,
            "default_tds_section": "194C",
            "bank_account_number": "12345678901234",
            "bank_ifsc": "HDFC0000123",
            "msme_udyam_number": "UDYAM-MH-01-0012345",
            "msme_category": "Micro",
            "msme_activity": "Manufacturing",
            "msme_credit_days": 30,
            "pan_status": "missing",
            "upi_vpa": "microtech@okhdfcbank",
        })
        self.assertEqual(st, 201)
        vid = vendor["id"]
        self.assertEqual(vendor["msme_category"], "Micro")
        self.assertEqual(vendor["pan_status"], "missing")

        # Create bill with acceptance_date -> Sec 206AA 20% TDS + msme_due_date
        st, _, bill = self._req("POST", "/api/bills", {
            "tenant_id": tid,
            "vendor_name": vendor["name"],
            "vendor_gstin": vgstin,
            "invoice_number": "MT-2026-01",
            "invoice_date": "2026-12-01",
            "acceptance_date": "2026-12-02",
            "hsn_sac": "998314",
            "description": "Precision hardware supply",
            "taxable_amount": 50000,
            "gst_rate": 18,
            "tds_section": "194C",
        })
        self.assertEqual(st, 200)
        self.assertEqual(bill["tds_rate"], 20.0)
        self.assertEqual(bill["tds_amount"], 10000.0)
        self.assertEqual(bill["msme_due_date"], "2027-01-01")
        self.assertEqual(bill["balance_due"], bill["net_payable"])
        self.assertEqual(bill["payment_status"], "unpaid")
        bid = bill["id"]

        # Approve & post bill -> fy_paid_cumulative increments by 50000
        st, _, post_res = self._req("POST", f"/api/bills/{bid}/approve-post?tenant_id={tid}", {"actor": "Priya Nair (Checker)"})
        self.assertEqual(st, 200)
        v_list = self._req("GET", f"/api/vendors?tenant_id={tid}")[2]
        v_after = next(v for v in v_list if v["id"] == vid)
        self.assertEqual(v_after["fy_paid_cumulative"], 50000.0)

        # Change bank details -> already-posted unpaid bill is flagged, status stays 'posted'
        st, _, _ = self._req("POST", f"/api/vendors/{vid}/bank-details?tenant_id={tid}", {
            "bank_account_number": "9999888877776666",
            "bank_ifsc": "ICIC0000456",
            "reason": "Account migration",
        })
        self.assertEqual(st, 200)
        bills = self._req("GET", f"/api/bills?tenant_id={tid}")[2]
        flagged_b = next(b for b in bills if b["id"] == bid)
        self.assertEqual(flagged_b["status"], "posted")
        self.assertEqual(flagged_b["beneficiary_reapproval_required"], 1)

        # Direct payment blocked with 409 while unverified
        st, _, _ = self._req("POST", "/api/payments/vendors", {
            "tenant_id": tid,
            "vendor_id": vid,
            "payment_mode": "NEFT",
            "allocations": [{"bill_id": bid, "amount": 10000}],
        })
        self.assertEqual(st, 409)

        # Verify beneficiary clears posted bill flag
        st, _, _ = self._req("POST", f"/api/vendors/{vid}/verify-beneficiary?tenant_id={tid}", {"actor": "Priya Nair (Checker)"})
        self.assertEqual(st, 200)
        bills = self._req("GET", f"/api/bills?tenant_id={tid}")[2]
        cleared_b = next(b for b in bills if b["id"] == bid)
        self.assertEqual(cleared_b["status"], "posted")
        self.assertEqual(cleared_b["beneficiary_reapproval_required"], 0)

        # Vendor summary endpoint
        st, _, summary = self._req("GET", f"/api/vendors/{vid}/summary?tenant_id={tid}")
        self.assertEqual(st, 200)
        self.assertTrue(summary["msme_status"]["is_msme"])
        self.assertEqual(summary["total_outstanding"], bill["net_payable"])

        # Reversing PURCHASE voucher decrements fy_paid_cumulative
        vch_id = post_res["voucher"]["id"]
        st, _, _ = self._req("POST", f"/api/vouchers/{vch_id}/reverse?tenant_id={tid}", {"reason": "Test reversal"})
        self.assertEqual(st, 200)
        v_list = self._req("GET", f"/api/vendors?tenant_id={tid}")[2]
        v_rev = next(v for v in v_list if v["id"] == vid)
        self.assertEqual(v_rev["fy_paid_cumulative"], 0.0)

    def test_02_direct_multi_bill_payment_and_controls(self):
        tid = "ten_vayu"
        vgstin = _make_gstin("29", "AABCP2222B", "1")
        st, _, vendor = self._req("POST", "/api/vendors", {
            "tenant_id": tid,
            "name": "Apex Logistics LLP",
            "gstin": vgstin,
            "bank_account_number": "5555666677778888",
            "bank_ifsc": "SBIN0001234",
            "upi_vpa": "apex@oksbi",
        })
        self.assertEqual(st, 201)
        vid = vendor["id"]

        b1 = self._req("POST", "/api/bills", {
            "tenant_id": tid, "vendor_name": vendor["name"], "vendor_gstin": vgstin,
            "invoice_number": "AL-101", "invoice_date": "2026-12-10",
            "description": "Freight charges", "taxable_amount": 20000, "gst_rate": 18,
        })[2]
        b2 = self._req("POST", "/api/bills", {
            "tenant_id": tid, "vendor_name": vendor["name"], "vendor_gstin": vgstin,
            "invoice_number": "AL-102", "invoice_date": "2026-12-12",
            "description": "Freight charges", "taxable_amount": 10000, "gst_rate": 18,
        })[2]
        self._req("POST", f"/api/bills/{b1['id']}/approve-post?tenant_id={tid}", {})
        self._req("POST", f"/api/bills/{b2['id']}/approve-post?tenant_id={tid}", {})

        # Overpayment blocked (422)
        st, _, _ = self._req("POST", "/api/payments/vendors", {
            "tenant_id": tid, "vendor_id": vid, "payment_mode": "NEFT",
            "allocations": [{"bill_id": b1["id"], "amount": 99999}],
        })
        self.assertEqual(st, 422)

        # Invalid RTGS < 2L blocked (422)
        st, _, _ = self._req("POST", "/api/payments/vendors", {
            "tenant_id": tid, "vendor_id": vid, "payment_mode": "RTGS",
            "allocations": [{"bill_id": b1["id"], "amount": 10000}],
        })
        self.assertEqual(st, 422)

        # Multi-bill partial + full payment with idempotency_key
        st, _, pay_res = self._req("POST", "/api/payments/vendors", {
            "tenant_id": tid,
            "vendor_id": vid,
            "payment_mode": "UPI",
            "utr_ref": "UPI-M2-001",
            "idempotency_key": "idem-m2-pay-1",
            "allocations": [
                {"bill_id": b1["id"], "amount": 10000},
                {"bill_id": b2["id"], "amount": b2["net_payable"]},
            ],
        })
        self.assertEqual(st, 201)
        self.assertEqual(pay_res["payment"]["total_amount"], round(10000 + b2["net_payable"], 2))
        self.assertEqual(pay_res["voucher"]["voucher_type"], "PAYMENT")
        self.assertEqual(pay_res["voucher"]["total_debit"], pay_res["voucher"]["total_credit"])

        # Idempotent retry
        st2, _, pay_res2 = self._req("POST", "/api/payments/vendors", {
            "tenant_id": tid,
            "vendor_id": vid,
            "payment_mode": "UPI",
            "idempotency_key": "idem-m2-pay-1",
            "allocations": [{"bill_id": b1["id"], "amount": 10000}],
        })
        self.assertEqual(st2, 201)
        self.assertEqual(pay_res2["payment"]["id"], pay_res["payment"]["id"])

        # Verify bill statuses
        bills = self._req("GET", f"/api/bills?tenant_id={tid}")[2]
        b1_after = next(b for b in bills if b["id"] == b1["id"])
        b2_after = next(b for b in bills if b["id"] == b2["id"])
        self.assertEqual(b1_after["payment_status"], "partially_paid")
        self.assertEqual(b1_after["balance_due"], round(b1["net_payable"] - 10000, 2))
        self.assertEqual(b2_after["payment_status"], "paid")
        self.assertEqual(b2_after["status"], "paid")

        # GET /api/payments/vendors
        st, _, plist = self._req("GET", f"/api/payments/vendors?tenant_id={tid}&vendor_id={vid}")
        self.assertEqual(st, 200)
        self.assertEqual(len(plist[0]["allocations"]), 2)

    def test_03_vendor_credits_and_advances(self):
        tid = "ten_vayu"
        vgstin = _make_gstin("27", "AABCC3333C", "1")
        vendor = self._req("POST", "/api/vendors", {
            "tenant_id": tid, "name": "CloudNine SaaS", "gstin": vgstin,
            "bank_account_number": "4444555566667777", "bank_ifsc": "HDFC0000222",
        })[2]
        vid = vendor["id"]

        bill = self._req("POST", "/api/bills", {
            "tenant_id": tid, "vendor_name": vendor["name"], "vendor_gstin": vgstin,
            "invoice_number": "CN-2026-01", "invoice_date": "2026-12-15",
            "description": "Cloud hosting", "taxable_amount": 20000, "gst_rate": 18,
        })[2]
        self._req("POST", f"/api/bills/{bill['id']}/approve-post?tenant_id={tid}", {})

        # Create ADVANCE
        st, _, adv_res = self._req("POST", "/api/vendor-credits", {
            "tenant_id": tid, "vendor_id": vid, "credit_type": "ADVANCE",
            "reference_number": "ADV-001", "total_amount": 10000, "payment_mode": "NEFT",
        })
        self.assertEqual(st, 201)
        self.assertEqual(adv_res["voucher"]["voucher_type"], "PAYMENT")
        adv_id = adv_res["credit"]["id"]

        # Apply ADVANCE to bill
        st, _, app_res = self._req("POST", f"/api/vendor-credits/{adv_id}/apply?tenant_id={tid}", {
            "bill_id": bill["id"], "amount": 10000,
        })
        self.assertEqual(st, 200)
        self.assertEqual(app_res["voucher"]["voucher_type"], "JOURNAL")
        self.assertEqual(app_res["credit"]["status"], "applied")
        self.assertEqual(app_res["bill"]["advance_adjusted"], 10000.0)
        self.assertEqual(app_res["bill"]["balance_due"], round(bill["net_payable"] - 10000, 2))
        self.assertEqual(app_res["bill"]["payment_status"], "partially_paid")

    def test_04_payment_batches_lifecycle_and_bank_recon(self):
        tid = "ten_kaveri"
        vgstin = _make_gstin("33", "AABCK4444D", "1")
        vendor = self._req("POST", "/api/vendors", {
            "tenant_id": tid, "name": "Kaveri Components", "gstin": vgstin,
            "bank_account_number": "7777888899990000", "bank_ifsc": "ICIC0000789",
        })[2]
        vid = vendor["id"]

        bill = self._req("POST", "/api/bills", {
            "tenant_id": tid, "vendor_name": vendor["name"], "vendor_gstin": vgstin,
            "invoice_number": "KC-501", "invoice_date": "2026-12-18",
            "description": "Components supply", "taxable_amount": 30000, "gst_rate": 18,
        })[2]
        self._req("POST", f"/api/bills/{bill['id']}/approve-post?tenant_id={tid}", {})

        # Create DRAFT batch
        st, _, batch = self._req("POST", "/api/payment-batches", {
            "tenant_id": tid,
            "payment_mode": "NEFT",
            "creator_id": "Rohan Mehta (Maker)",
            "items": [{"bill_id": bill["id"], "amount": 20000}],
        })
        self.assertEqual(st, 201)
        self.assertEqual(batch["status"], "DRAFT")
        bid_batch = batch["id"]
        item_id = batch["items"][0]["id"]

        # Direct payment exceeding available (net_payable - 20000) blocked with 409
        st, _, _ = self._req("POST", "/api/payments/vendors", {
            "tenant_id": tid, "vendor_id": vid, "payment_mode": "NEFT",
            "allocations": [{"bill_id": bill["id"], "amount": 20000}],
        })
        self.assertEqual(st, 409)

        # Schedule
        st, _, batch = self._req("POST", f"/api/payment-batches/{bid_batch}/schedule?tenant_id={tid}", {"scheduled_date": "2026-12-28"})
        self.assertEqual(st, 200)
        self.assertEqual(batch["status"], "SCHEDULED")

        # Maker-Checker violation (approver_id == creator_id -> 403)
        st, _, _ = self._req("POST", f"/api/payment-batches/{bid_batch}/approve?tenant_id={tid}", {"approver_id": "Rohan Mehta (Maker)"})
        self.assertEqual(st, 403)

        # Approve
        st, _, batch = self._req("POST", f"/api/payment-batches/{bid_batch}/approve?tenant_id={tid}", {"approver_id": "Priya Nair (Checker)"})
        self.assertEqual(st, 200)
        self.assertEqual(batch["status"], "APPROVED")

        # Import matching bank transaction before execute to test auto-reconcile
        self._req("POST", "/api/bank-transactions/import-csv", {
            "tenant_id": tid,
            "csv_text": "date,utr,description,amount,type\n2026-12-28,UTRBATCH9901,NEFT Kaveri Components,20000,DEBIT\n",
        })

        # Execute batch
        st, _, batch = self._req("POST", f"/api/payment-batches/{bid_batch}/execute?tenant_id={tid}", {
            "utr_map": {item_id: "UTRBATCH9901"},
            "execution_date": "2026-12-28",
        })
        self.assertEqual(st, 200)
        self.assertEqual(batch["status"], "PAID")
        self.assertEqual(batch["items"][0]["status"], "PAID")

        # Verify auto-reconcile
        btxs = self._req("GET", f"/api/bank-transactions?tenant_id={tid}")[2]
        matched_btx = next(t for t in btxs if t["utr_ref"] == "UTRBATCH9901")
        self.assertEqual(matched_btx["match_status"], "matched")
        self.assertEqual(matched_btx["matched_doc_type"], "payment_batch_item")

        # Reverse batch -> REVERSAL voucher & bill balance restored
        st, _, batch = self._req("POST", f"/api/payment-batches/{bid_batch}/fail-or-reverse?tenant_id={tid}", {
            "outcome": "REVERSED", "reason": "Wrong beneficiary",
        })
        self.assertEqual(st, 200)
        self.assertEqual(batch["status"], "REVERSED")

        # Confirm-match partial DEBIT bank transaction on remaining bill
        self._req("POST", "/api/bank-transactions/import-csv", {
            "tenant_id": tid,
            "csv_text": "date,utr,description,amount,type\n2026-12-29,UTRPARTIAL01,NEFT Partial KC-501,15000,DEBIT\n",
        })
        btxs = self._req("GET", f"/api/bank-transactions?tenant_id={tid}")[2]
        part_btx = next(t for t in btxs if t["utr_ref"] == "UTRPARTIAL01")
        st, _, cm_res = self._req("POST", f"/api/bank-transactions/{part_btx['id']}/confirm-match?tenant_id={tid}", {
            "doc_type": "bill", "doc_id": bill["id"],
        })
        self.assertEqual(st, 200)
        bills = self._req("GET", f"/api/bills?tenant_id={tid}")[2]
        b_part = next(b for b in bills if b["id"] == bill["id"])
        self.assertEqual(b_part["payment_status"], "partially_paid")
        self.assertEqual(b_part["balance_due"], round(bill["net_payable"] - 15000, 2))

    def test_05_razorpayx_webhook_payout_lifecycle(self):
        tid = "ten_kaveri"
        vgstin = _make_gstin("29", "AABCW5555E", "1")
        vendor = self._req("POST", "/api/vendors", {
            "tenant_id": tid, "name": "Webhook Tech", "gstin": vgstin,
            "bank_account_number": "1111000022223333", "bank_ifsc": "HDFC0000555",
        })[2]
        bill = self._req("POST", "/api/bills", {
            "tenant_id": tid, "vendor_name": vendor["name"], "vendor_gstin": vgstin,
            "invoice_number": "WH-001", "invoice_date": "2026-12-20",
            "description": "SaaS license", "taxable_amount": 10000, "gst_rate": 18,
        })[2]
        self._req("POST", f"/api/bills/{bill['id']}/approve-post?tenant_id={tid}", {})

        batch = self._req("POST", "/api/payment-batches", {
            "tenant_id": tid, "payment_mode": "NEFT", "creator_id": "Maker",
            "items": [{"bill_id": bill["id"], "amount": 5000}],
        })[2]
        self._req("POST", f"/api/payment-batches/{batch['id']}/approve?tenant_id={tid}", {"approver_id": "Checker"})
        item_id = batch["items"][0]["id"]

        # payout.processed webhook
        raw, sig = self._sign_webhook({
            "event": "payout.processed",
            "tenant_id": tid,
            "payload": {"payout": {"entity": {"utr": "RZPUTR777", "notes": {"batch_item_id": item_id, "batch_id": batch["id"]}}}},
        })
        req = urllib.request.Request(
            f"{self.base_url}/api/webhooks/razorpayx",
            data=raw,
            headers={"Content-Type": "application/json", "X-Razorpay-Signature": sig, "X-Razorpay-Event-Id": "evt_proc_1"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            res = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(res["items_updated"], 1)

        # payout.reversed webhook
        raw2, sig2 = self._sign_webhook({
            "event": "payout.reversed",
            "tenant_id": tid,
            "payload": {"payout": {"entity": {"utr": "RZPUTR777", "failure_reason": "Account frozen", "notes": {"batch_item_id": item_id, "batch_id": batch["id"]}}}},
        })
        req2 = urllib.request.Request(
            f"{self.base_url}/api/webhooks/razorpayx",
            data=raw2,
            headers={"Content-Type": "application/json", "X-Razorpay-Signature": sig2, "X-Razorpay-Event-Id": "evt_rev_1"},
            method="POST",
        )
        with urllib.request.urlopen(req2, timeout=10) as resp:
            res2 = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(res2["items_updated"], 1)
        batches = self._req("GET", f"/api/payment-batches?tenant_id={tid}")[2]
        b_after = next(b for b in batches if b["id"] == batch["id"])
        self.assertEqual(b_after["status"], "REVERSED")

    def test_06_aging_dashboard_tds_challan_and_exports(self):
        tid = "ten_meridian"
        st, _, aging = self._req("GET", f"/api/payables/aging?tenant_id={tid}")
        self.assertEqual(st, 200)
        self.assertAlmostEqual(sum(aging["buckets"].values()), aging["ap_total"], places=2)

        st, _, dash = self._req("GET", f"/api/dashboard?tenant_id={tid}")
        self.assertEqual(st, 200)
        self.assertEqual(dash["ap_total"], aging["ap_total"])
        self.assertEqual(dash["ap_buckets"], aging["buckets"])

        # TDS Challan validation & creation
        st, _, _ = self._req("POST", "/api/tds/challans", {
            "tenant_id": tid, "tds_section": "194C", "bsr_code": "123",
            "challan_serial_no": "12345", "deposit_date": "2026-12-28", "tds_amount": 5000,
        })
        self.assertEqual(st, 422)

        st, _, ch_res = self._req("POST", "/api/tds/challans", {
            "tenant_id": tid, "tds_section": "194C", "bsr_code": "0510002",
            "challan_serial_no": "00421", "deposit_date": "2026-12-28",
            "tds_amount": 5000, "interest_amount": 250, "late_fee_amount": 0,
        })
        self.assertEqual(st, 201)
        self.assertEqual(ch_res["voucher"]["total_debit"], 5250.0)
        self.assertEqual(ch_res["voucher"]["total_credit"], 5250.0)

        st, _, tds_sum = self._req("GET", f"/api/tds/summary?tenant_id={tid}")
        self.assertEqual(st, 200)
        self.assertGreaterEqual(tds_sum["totals"]["deposited_tds"], 5000.0)

        # Form 26Q CSV
        st, _, csv_26q = self._req("GET", f"/api/exports/tds-26q-csv?tenant_id={tid}")
        self.assertEqual(st, 200)
        self.assertIn("Ready For 26Q", csv_26q)
        self.assertIn("206AA Applied", csv_26q)

        # Tally XML filtered by voucher_type=PAYMENT
        st, _, xml_pay = self._req("GET", f"/api/exports/tally-xml?tenant_id={tid}&voucher_type=PAYMENT")
        self.assertEqual(st, 200)
        self.assertIn('<VOUCHER VCHTYPE="Payment"', xml_pay)
        self.assertNotIn('<VOUCHER VCHTYPE="Purchase"', xml_pay)

        # Payout batch CSV export gates & 4 bank formats
        vgstin = _make_gstin("27", "AABCE6666F", "1")
        vendor = self._req("POST", "/api/vendors", {
            "tenant_id": tid, "name": "Export Vendor", "gstin": vgstin,
            "bank_account_number": "2222333344445555", "bank_ifsc": "SBIN0000999",
        })[2]
        bill = self._req("POST", "/api/bills", {
            "tenant_id": tid, "vendor_name": vendor["name"], "vendor_gstin": vgstin,
            "invoice_number": "EXP-001", "invoice_date": "2026-12-20",
            "description": "Export test", "taxable_amount": 10000, "gst_rate": 18,
        })[2]
        self._req("POST", f"/api/bills/{bill['id']}/approve-post?tenant_id={tid}", {})
        batch = self._req("POST", "/api/payment-batches", {
            "tenant_id": tid, "payment_mode": "NEFT", "creator_id": "Maker",
            "items": [{"bill_id": bill["id"], "amount": 5000}],
        })[2]
        # DRAFT batch export blocked (409)
        st, _, _ = self._req("GET", f"/api/exports/payout-batch-csv?tenant_id={tid}&batch_id={batch['id']}")
        self.assertEqual(st, 409)

        self._req("POST", f"/api/payment-batches/{batch['id']}/approve?tenant_id={tid}", {"approver_id": "Checker"})
        for fmt in ("GENERIC_CSV", "HDFC_ENET", "ICICI_CIB", "SBI_CMP"):
            st, _, csv_out = self._req("GET", f"/api/exports/payout-batch-csv?tenant_id={tid}&batch_id={batch['id']}&bank_format={fmt}")
            self.assertEqual(st, 200)
            self.assertIn("Export Vendor", csv_out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
