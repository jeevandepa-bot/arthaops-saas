"""
Comprehensive automated API & accounting invariant test suite for ArthaOps.
Uses Python stdlib unittest + urllib + a live uvicorn thread backed by an isolated temp SQLite DB.

Covers:
1. Health endpoint & security headers middleware
2. GSTIN mod-36 checksum & complete state-code validation
3. TDS Finance Act 2025 rules (194I monthly ₹50k threshold, 194C single vs annual)
4. Multi-tenant onboarding (POST /api/tenants) + strict cross-tenant isolation
5. Vendor & Customer Master APIs + bank change -> beneficiary_verified=0 -> hard gate on approve-post -> verify-beneficiary unblocks
6. Exact duplicate blocking & idempotent posting
7. Immutable ledger & voucher triggers + MCA Edit Log Rule 3(1) triggers
8. Balanced voucher posting & reversal workflow
9. Multipart file uploads (bill upload-file & bank upload-csv) + JSON backward compatibility
10. Sales invoice GSTIN check, SALES_INVOICE_CREATED audit, record-payment (RECEIPT voucher), reminder-template
11. GST IMS 1-period credit note pending rule + Oct 2025 recomputation advisory note
12. Integrations API (masked secret hints only, zero plaintext secrets) + RazorpayX HMAC-SHA256 webhook & atomic event dedupe
13. Exports (TallyPrime XML with GUID/REMOTEID/EFFECTIVEDATE/PARTYLEDGERNAME, Purchase Register CSV, TDS CSV, MCA Edit Log CSV)
"""

import hashlib
import hmac
import json
import os
import socket
import sqlite3
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

# Set isolated temporary DB BEFORE importing backend modules
_TMP_DIR = tempfile.TemporaryDirectory(prefix="arthaops_test_")
_TEST_DB = os.path.join(_TMP_DIR.name, "test_arthaops.db")
os.environ["ARTHAOPS_DB_PATH"] = _TEST_DB
os.environ["RAZORPAYX_WEBHOOK_SECRET"] = "test_rzpx_secret_12345"

import sys
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import uvicorn
from backend import db as db_mod
from backend.rules import compute_gstin_checksum, compute_tds, validate_gstin
from backend.main import app


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _make_gstin(state: str = "29", pan: str = "AABCT1234K", entity: str = "1") -> str:
    prefix = f"{state}{pan}{entity}Z"
    return prefix + compute_gstin_checksum(prefix)


class ArthaOpsApiTests(unittest.TestCase):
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

    def _req(self, method: str, path: str, data=None, headers=None, raw_bytes=None):
        hdrs = dict(headers or {})
        body = None
        if raw_bytes is not None:
            body = raw_bytes
        elif data is not None:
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

    def _multipart(self, path: str, fields: dict, file_field: str, filename: str, file_bytes: bytes, content_type: str = "text/plain"):
        boundary = "----ArthaOpsTestBoundary7MA4YWxkTrZu0gW"
        parts = []
        for k, v in fields.items():
            parts.append(
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{k}"\r\n\r\n'
                f"{v}\r\n".encode("utf-8")
            )
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'
            f"Content-Type: {content_type}\r\n\r\n".encode("utf-8")
            + file_bytes
            + b"\r\n"
        )
        parts.append(f"--{boundary}--\r\n".encode("utf-8"))
        body = b"".join(parts)
        return self._req(
            "POST",
            path,
            raw_bytes=body,
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )

    def test_01_health_and_security_headers(self):
        status, headers, body = self._req("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(body["status"], "ok")
        self.assertTrue(body["db_ok"])
        self.assertGreaterEqual(body["tenants"], 3)
        self.assertEqual(headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(headers.get("Referrer-Policy"), "strict-origin-when-cross-origin")
        self.assertEqual(headers.get("X-Frame-Options"), "SAMEORIGIN")

    def test_02_gstin_checksum_and_tds_rules(self):
        valid = _make_gstin("29", "AABCM4521R", "1")
        ok, _ = validate_gstin(valid)
        self.assertTrue(ok)
        bad_chk = valid[:-1] + ("A" if valid[-1] != "A" else "B")
        ok, msg = validate_gstin(bad_chk)
        self.assertFalse(ok)
        self.assertIn("checksum", msg.lower())
        # Full state code check (Goa = 30, Ladakh = 38)
        self.assertTrue(validate_gstin(_make_gstin("30", "AABCG1234L", "1"))[0])
        self.assertTrue(validate_gstin(_make_gstin("38", "AABCL1234M", "1"))[0])
        self.assertFalse(validate_gstin("98AABCT1234K1Z1")[0])

        # Finance Act 2025 TDS 194I monthly threshold ₹50k
        self.assertFalse(compute_tds(40000, "194I", 0)["threshold_crossed"])
        r_194i = compute_tds(55000, "194I", 0)
        self.assertTrue(r_194i["threshold_crossed"])
        self.assertEqual(r_194i["tds_amount"], 5500.0)

        # 194C single bill ₹30k vs annual aggregate ₹1L
        self.assertFalse(compute_tds(20000, "194C", 10000)["threshold_crossed"])
        self.assertTrue(compute_tds(32000, "194C", 0)["threshold_crossed"])
        self.assertTrue(compute_tds(15000, "194C", 90000)["threshold_crossed"])

    def test_03_tenant_onboarding_and_isolation(self):
        gstin = _make_gstin("24", "AABCN9988P", "1")
        status, _, tenant = self._req("POST", "/api/tenants", {
            "name": "Narmada SaaS Pvt Ltd",
            "gstin": gstin,
            "monthly_fee_inr": 5000,
            "opening_bank_balance": 250000,
        })
        self.assertEqual(status, 201)
        tid = tenant["id"]
        self.assertEqual(tenant["state_code"], "24")
        self.assertEqual(tenant["state_name"], "Gujarat")

        # Duplicate GSTIN rejected
        s_dup, _, _ = self._req("POST", "/api/tenants", {"name": "Dup", "gstin": gstin})
        self.assertEqual(s_dup, 409)

        # Bad GSTIN checksum rejected
        s_bad, _, _ = self._req("POST", "/api/tenants", {"name": "Bad", "gstin": gstin[:-1] + ("0" if gstin[-1] != "0" else "1")})
        self.assertEqual(s_bad, 422)

        # Verify initialized COA, compliance tasks, integrations, and opening balance voucher
        _, _, dash = self._req("GET", f"/api/dashboard?tenant_id={tid}")
        self.assertEqual(dash["cash_balance"], 250000.0)
        _, _, tasks = self._req("GET", f"/api/compliance?tenant_id={tid}")
        self.assertGreaterEqual(len(tasks), 6)
        _, _, ints = self._req("GET", f"/api/integrations?tenant_id={tid}")
        self.assertEqual(len(ints), 5)

        # Cross-tenant isolation: ten_meridian bills must not appear in new tenant
        _, _, new_bills = self._req("GET", f"/api/bills?tenant_id={tid}")
        self.assertEqual(len(new_bills), 0)
        s_x, _, _ = self._req("GET", f"/api/bills?tenant_id=ten_does_not_exist")
        self.assertEqual(s_x, 404)

    def test_04_vendor_beneficiary_hard_gate_and_customer_master(self):
        tid = "ten_vayu"
        vgstin = _make_gstin("27", "AABCV5544R", "1")
        st, _, vendor = self._req("POST", "/api/vendors", {
            "tenant_id": tid,
            "name": "VoltCloud Networks LLP",
            "gstin": vgstin,
            "default_tds_section": "194J_TECH",
            "bank_account_number": "98765432109876",
            "bank_ifsc": "HDFC0000999",
        })
        self.assertEqual(st, 201)
        self.assertEqual(vendor["bank_account_masked"], "XXXX-XXXX-9876")
        vid = vendor["id"]

        # Create clean bill for this vendor
        st, _, bill = self._req("POST", "/api/bills", {
            "tenant_id": tid,
            "vendor_name": vendor["name"],
            "vendor_gstin": vgstin,
            "invoice_number": "VC-2026-001",
            "invoice_date": "2026-12-20",
            "hsn_sac": "998314",
            "description": "Cloud CDN & networking",
            "taxable_amount": 40000,
            "gst_rate": 18,
            "tds_section": "194J_TECH",
        })
        self.assertEqual(st, 200)
        bid = bill["id"]

        # Bank detail update resets beneficiary_verified=0 and flags open bill
        st, _, updated_v = self._req("POST", f"/api/vendors/{vid}/bank-details?tenant_id={tid}", {
            "bank_account_number": "1111222233334444",
            "bank_ifsc": "ICIC0000123",
            "reason": "Vendor requested account change",
        })
        self.assertEqual(st, 200)
        self.assertEqual(updated_v["beneficiary_verified"], 0)
        self.assertEqual(updated_v["bank_account_masked"], "XXXX-XXXX-4444")

        # Hard gate: approve-post MUST fail with 409 while unverified
        st_blk, _, blk_body = self._req("POST", f"/api/bills/{bid}/approve-post?tenant_id={tid}", {"actor": "Checker"})
        self.assertEqual(st_blk, 409)
        self.assertIn("beneficiary", blk_body["detail"].lower())

        # Checker verifies beneficiary -> clears flag -> approve-post succeeds idempotently
        st_ver, _, ver_v = self._req("POST", f"/api/vendors/{vid}/verify-beneficiary?tenant_id={tid}", {"actor": "Senior Checker"})
        self.assertEqual(st_ver, 200)
        self.assertEqual(ver_v["beneficiary_verified"], 1)

        st_post, _, posted = self._req("POST", f"/api/bills/{bid}/approve-post?tenant_id={tid}", {
            "actor": "Senior Checker",
            "idempotency_key": "test-idem-vc-001",
        })
        self.assertEqual(st_post, 200)
        self.assertEqual(posted["bill"]["status"], "posted")
        vch_id = posted["voucher"]["id"]

        # Repeat approve-post is idempotent no-op
        st_rep, _, rep = self._req("POST", f"/api/bills/{bid}/approve-post?tenant_id={tid}", {
            "actor": "Senior Checker",
            "idempotency_key": "test-idem-vc-001",
        })
        self.assertEqual(st_rep, 200)
        self.assertIn("idempotent", rep["message"].lower())

        # Exact duplicate bill blocked from posting
        st_d, _, dup_bill = self._req("POST", "/api/bills", {
            "tenant_id": tid,
            "vendor_name": vendor["name"],
            "vendor_gstin": vgstin,
            "invoice_number": "VC-2026-001",
            "invoice_date": "2026-12-21",
            "hsn_sac": "998314",
            "description": "Duplicate attempt",
            "taxable_amount": 40000,
            "gst_rate": 18,
        })
        self.assertEqual(st_d, 200)
        self.assertEqual(dup_bill["status"], "needs_review")
        st_dpost, _, _ = self._req("POST", f"/api/bills/{dup_bill['id']}/approve-post?tenant_id={tid}", {"actor": "Checker"})
        self.assertEqual(st_dpost, 409)

        # Voucher reversal succeeds once, then rejects second reversal
        st_rev, _, rev = self._req("POST", f"/api/vouchers/{vch_id}/reverse?tenant_id={tid}", {"reason": "Test reversal"})
        self.assertEqual(st_rev, 200)
        self.assertEqual(rev["reversal_voucher"]["voucher_type"], "REVERSAL")
        st_rev2, _, _ = self._req("POST", f"/api/vouchers/{vch_id}/reverse?tenant_id={tid}", {"reason": "Second"})
        self.assertEqual(st_rev2, 409)

        # Customer create + list
        cgstin = _make_gstin("27", "AABCC7788K", "1")
        st_c, _, cust = self._req("POST", "/api/customers", {
            "tenant_id": tid,
            "name": "Apex Retail India",
            "gstin": cgstin,
            "email": "ap@apexretail.in",
            "phone": "+91-9820099988",
        })
        self.assertEqual(st_c, 201)
        _, _, custs = self._req("GET", f"/api/customers?tenant_id={tid}")
        self.assertTrue(any(c["id"] == cust["id"] for c in custs))

    def test_05_immutable_ledger_and_audit_triggers(self):
        conn = sqlite3.connect(_TEST_DB)
        try:
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("UPDATE ledger_entries SET debit = 999999")
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("DELETE FROM ledger_entries")
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("UPDATE audit_log SET action = 'TAMPERED'")
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("DELETE FROM audit_log")
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("DELETE FROM vouchers")
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute("UPDATE vouchers SET total_debit = 1")
        finally:
            conn.close()

    def test_06_multipart_uploads(self):
        tid = "ten_meridian"
        bill_txt = (
            "Vendor: Zenith Legal LLP\n"
            f"GSTIN: {_make_gstin('29', 'AABCZ1122L', '1')}\n"
            "Invoice No: ZL-2026-88\n"
            "Date: 2026-12-22\n"
            "SAC: 998211\n"
            "Description: Corporate legal advisory\n"
            "Taxable Amount: 60000\n"
            "GST @ 18%\n"
        ).encode("utf-8")
        st, _, parsed = self._multipart("/api/bills/upload-file", {"tenant_id": tid}, "file", "zenith_bill.txt", bill_txt)
        self.assertEqual(st, 200)
        self.assertEqual(parsed["invoice_number"], "ZL-2026-88")
        self.assertEqual(parsed["taxable_amount"], 60000.0)
        self.assertEqual(parsed["tds_section"], "194J_PROF")
        self.assertEqual(parsed["source_filename"], "zenith_bill.txt")

        csv_bytes = (
            "date,utr,description,amount,type\n"
            "2026-12-29,UTRTEST99001,NEFT CR AR-2627-0113 BHARAT LOGISTICS,531000,CREDIT\n"
            "2026-12-29,UTRTEST99002,IMPS DR BANK FEE,118,DEBIT\n"
        ).encode("utf-8-sig")
        st_csv, _, res = self._multipart("/api/bank-transactions/upload-csv", {"tenant_id": tid}, "file", "dec_stmt.csv", csv_bytes, "text/csv")
        self.assertEqual(st_csv, 200)
        self.assertEqual(res["imported"], 2)
        self.assertEqual(res["skipped"], 0)
        # Re-upload same CSV skips duplicates
        st_csv2, _, res2 = self._multipart("/api/bank-transactions/upload-csv", {"tenant_id": tid}, "file", "dec_stmt.csv", csv_bytes, "text/csv")
        self.assertEqual(st_csv2, 200)
        self.assertEqual(res2["imported"], 0)
        self.assertEqual(res2["skipped"], 2)

    def test_07_invoice_payment_and_reminder_template(self):
        tid = "ten_kaveri"
        cgstin = _make_gstin("33", "AABCH3344M", "1")
        st, _, inv = self._req("POST", "/api/invoices", {
            "tenant_id": tid,
            "customer_name": "Helios Systems India",
            "customer_gstin": cgstin,
            "description": "UI/UX Sprint Retainer",
            "taxable_amount": 100000,
            "gst_rate": 18,
            "due_days": 15,
        })
        self.assertEqual(st, 200)
        inv_id = inv["id"]
        self.assertEqual(inv["total_amount"], 118000.0)

        # Invalid customer GSTIN rejected
        st_bad, _, _ = self._req("POST", "/api/invoices", {
            "tenant_id": tid,
            "customer_name": "Bad",
            "customer_gstin": cgstin[:-1] + ("9" if cgstin[-1] != "9" else "8"),
            "description": "Bad",
            "taxable_amount": 10000,
        })
        self.assertEqual(st_bad, 422)

        # Reminder template
        st_r, _, rem = self._req("GET", f"/api/invoices/{inv_id}/reminder-template?tenant_id={tid}")
        self.assertEqual(st_r, 200)
        self.assertIn(inv["invoice_number"], rem["whatsapp_message"])
        self.assertIn("https://wa.me/", rem["whatsapp_url"])
        self.assertIn("mailto:", rem["mailto_url"])

        # Partial payment then final payment
        st_p1, _, p1 = self._req("POST", f"/api/invoices/{inv_id}/record-payment?tenant_id={tid}", {
            "amount": 50000,
            "mode": "UPI",
            "utr_ref": "UPI-PART-01",
        })
        self.assertEqual(st_p1, 200)
        self.assertEqual(p1["invoice"]["status"], "partially_paid")
        self.assertEqual(p1["voucher"]["voucher_type"], "RECEIPT")

        st_p2, _, p2 = self._req("POST", f"/api/invoices/{inv_id}/record-payment?tenant_id={tid}", {
            "amount": 68000,
            "mode": "NEFT",
            "utr_ref": "NEFT-FINAL-02",
        })
        self.assertEqual(st_p2, 200)
        self.assertEqual(p2["invoice"]["status"], "paid")

        # Audit log recorded SALES_INVOICE_CREATED and INVOICE_PAYMENT_RECORDED
        _, _, logs = self._req("GET", f"/api/audit-log?tenant_id={tid}")
        actions = {l["action"] for l in logs}
        self.assertIn("SALES_INVOICE_CREATED", actions)
        self.assertIn("INVOICE_PAYMENT_RECORDED", actions)

    def test_08_ims_credit_note_1_period_rule(self):
        tid = "ten_meridian"
        st, _, ims = self._req("GET", f"/api/ims?tenant_id={tid}")
        self.assertEqual(st, 200)
        self.assertIn("recompute GSTR-2B", ims["summary"]["gstr3b_note"])
        cn = next(i for i in ims["items"] if i["doc_type"] == "CN" and i["pending_periods_held"] >= 1)
        st_blk, _, _ = self._req("POST", f"/api/ims/{cn['id']}/action?tenant_id={tid}", {"ims_action": "pending"})
        self.assertEqual(st_blk, 409)
        st_ok, _, updated = self._req("POST", f"/api/ims/{cn['id']}/action?tenant_id={tid}", {"ims_action": "accepted"})
        self.assertEqual(st_ok, 200)
        self.assertEqual(updated["ims_action"], "accepted")

    def test_09_integrations_and_razorpayx_webhook(self):
        tid = "ten_meridian"
        raw_secret = "rzp_live_supersecret_value_XYZ9"
        st, _, updated = self._req("POST", f"/api/integrations/razorpayx?tenant_id={tid}", {
            "status": "configured",
            "environment": "sandbox",
            "account_identifier": "rzp_test_ABC123",
            "secret": raw_secret,
        })
        self.assertEqual(st, 200)
        self.assertTrue(updated["has_secret"])
        self.assertEqual(updated["secret_hint"], "••••XYZ9")
        self.assertNotIn(raw_secret, json.dumps(updated))
        self.assertIn("/api/webhooks/razorpayx", updated["webhook_url"])

        # GET /api/integrations must NEVER leak raw secret
        _, _, all_ints = self._req("GET", f"/api/integrations?tenant_id={tid}")
        self.assertNotIn(raw_secret, json.dumps(all_ints))

        # Verify audit log does NOT leak raw secret
        _, _, logs = self._req("GET", f"/api/audit-log?tenant_id={tid}")
        self.assertNotIn(raw_secret, json.dumps(logs))

        # RazorpayX HMAC-SHA256 webhook: missing sig -> 401, bad sig -> 401, valid -> accepted, retry -> duplicate_ignored
        payload = json.dumps({"event": "payout.processed", "tenant_id": tid, "event_id": "evt_test_001"}).encode("utf-8")
        st_no, _, _ = self._req("POST", "/api/webhooks/razorpayx", raw_bytes=payload, headers={"Content-Type": "application/json"})
        self.assertEqual(st_no, 401)
        st_bad, _, _ = self._req("POST", "/api/webhooks/razorpayx", raw_bytes=payload, headers={"Content-Type": "application/json", "X-Razorpay-Signature": "deadbeef"})
        self.assertEqual(st_bad, 401)
        sig = hmac.new(b"test_rzpx_secret_12345", payload, hashlib.sha256).hexdigest()
        st_ok, _, wres = self._req(
            "POST",
            "/api/webhooks/razorpayx",
            raw_bytes=payload,
            headers={"Content-Type": "application/json", "X-Razorpay-Signature": sig, "X-Razorpay-Event-Id": "evt_test_001"},
        )
        self.assertEqual(st_ok, 200)
        self.assertEqual(wres["status"], "accepted")
        self.assertTrue(wres["signature_verified"])
        st_dup, _, wdup = self._req(
            "POST",
            "/api/webhooks/razorpayx",
            raw_bytes=payload,
            headers={"Content-Type": "application/json", "X-Razorpay-Signature": sig, "X-Razorpay-Event-Id": "evt_test_001"},
        )
        self.assertEqual(st_dup, 200)
        self.assertEqual(wdup["status"], "duplicate_ignored")

    def test_10_exports_and_tally_xml_tags(self):
        tid = "ten_meridian"
        st_xml, _, xml = self._req("GET", f"/api/exports/tally-xml?tenant_id={tid}")
        self.assertEqual(st_xml, 200)
        self.assertIn("<ENVELOPE>", xml)
        self.assertIn("<GUID>ARTHAOPS-ten_meridian-", xml)
        self.assertIn("<REMOTEID>", xml)
        self.assertIn("<EFFECTIVEDATE>", xml)
        self.assertIn("<PARTYLEDGERNAME>", xml)

        for ep, expected_hdr in [
            (f"/api/exports/purchase-register-csv?tenant_id={tid}", "Invoice Date"),
            (f"/api/exports/tds-csv?tenant_id={tid}", "TDS Section"),
            (f"/api/exports/audit-log-csv?tenant_id={tid}", "Rule Version"),
        ]:
            st, _, text = self._req("GET", ep)
            self.assertEqual(st, 200)
            self.assertIn(expected_hdr, text)


if __name__ == "__main__":
    unittest.main(verbosity=2)
