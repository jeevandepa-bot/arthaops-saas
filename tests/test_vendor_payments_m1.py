import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

os.environ.setdefault("ARTHAOPS_DISABLE_FIRESTORE", "1")

import backend.db as db_mod
from backend.firestore_sync import SYNC_TABLES
from backend.rules import (
    compute_ap_aging,
    compute_msme_due_date,
    compute_tds,
    match_bank_transaction,
    validate_ifsc,
    validate_pan,
    validate_payment_rail,
    validate_udyam,
)
from backend.seed import ensure_seeded


class VendorPaymentsM1Test(unittest.TestCase):
    def setUp(self):
        self._tmpdir = tempfile.TemporaryDirectory()
        self._orig_db_path = db_mod.DB_PATH
        db_mod.DB_PATH = Path(self._tmpdir.name) / "test_m1.db"

    def tearDown(self):
        db_mod.DB_PATH = self._orig_db_path
        self._tmpdir.cleanup()

    def test_01_idempotent_init_db_migration_and_backfill(self):
        # Create a legacy pre-M1 database without new vendors/bills columns or M1 tables
        conn = db_mod.get_connection()
        conn.executescript(
            """
            CREATE TABLE tenants (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                gstin TEXT NOT NULL,
                pan TEXT NOT NULL,
                state_code TEXT NOT NULL,
                state_name TEXT NOT NULL,
                monthly_fee_inr REAL NOT NULL DEFAULT 4000,
                infra_cost_inr REAL NOT NULL DEFAULT 400,
                ocr_api_cost_inr REAL NOT NULL DEFAULT 300,
                support_cost_inr REAL NOT NULL DEFAULT 800,
                created_at TEXT NOT NULL
            );
            CREATE TABLE vendors (
                id TEXT PRIMARY KEY,
                tenant_id TEXT NOT NULL,
                name TEXT NOT NULL,
                gstin TEXT NOT NULL,
                pan TEXT NOT NULL,
                state_code TEXT NOT NULL,
                default_tds_section TEXT,
                bank_account_masked TEXT NOT NULL,
                bank_ifsc TEXT NOT NULL,
                beneficiary_verified INTEGER NOT NULL DEFAULT 1,
                beneficiary_changed_at TEXT,
                fy_paid_cumulative REAL NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );
            CREATE TABLE bills (
                id TEXT PRIMARY KEY,
                tenant_id TEXT NOT NULL,
                vendor_id TEXT,
                vendor_name TEXT NOT NULL,
                vendor_gstin TEXT NOT NULL,
                vendor_state_code TEXT NOT NULL,
                invoice_number TEXT NOT NULL,
                invoice_date TEXT NOT NULL,
                due_date TEXT NOT NULL,
                hsn_sac TEXT NOT NULL,
                description TEXT NOT NULL,
                taxable_amount REAL NOT NULL,
                gst_rate REAL NOT NULL,
                cgst_amount REAL NOT NULL DEFAULT 0,
                sgst_amount REAL NOT NULL DEFAULT 0,
                igst_amount REAL NOT NULL DEFAULT 0,
                gross_amount REAL NOT NULL,
                tds_section TEXT,
                tds_rate REAL NOT NULL DEFAULT 0,
                tds_amount REAL NOT NULL DEFAULT 0,
                net_payable REAL NOT NULL,
                source_type TEXT NOT NULL DEFAULT 'upload',
                source_filename TEXT,
                ocr_confidence REAL NOT NULL DEFAULT 0.96,
                status TEXT NOT NULL,
                exceptions_json TEXT NOT NULL DEFAULT '[]',
                rule_version TEXT NOT NULL,
                maker_id TEXT NOT NULL,
                checker_id TEXT,
                voucher_id TEXT,
                idempotency_key TEXT UNIQUE,
                beneficiary_reapproval_required INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            INSERT INTO tenants (id, name, gstin, pan, state_code, state_name, created_at)
            VALUES ('ten_legacy', 'Legacy Co', '29AABCM4521R1Z0', 'AABCM4521R', '29', 'Karnataka', '2026-12-01T00:00:00Z');
            INSERT INTO bills (
                id, tenant_id, vendor_name, vendor_gstin, vendor_state_code,
                invoice_number, invoice_date, due_date, hsn_sac, description,
                taxable_amount, gst_rate, gross_amount, net_payable, status,
                rule_version, maker_id, created_at, updated_at
            ) VALUES
                ('b_posted', 'ten_legacy', 'Vendor A', '29AABCC1234D1Z7', '29', 'INV-1', '2026-12-01', '2026-12-31', '998314', 'Svc', 10000, 18, 11800, 11600, 'posted', 'IN-1', 'Maker', '2026-12-01T00:00:00Z', '2026-12-01T00:00:00Z'),
                ('b_approved', 'ten_legacy', 'Vendor A', '29AABCC1234D1Z7', '29', 'INV-2', '2026-12-02', '2027-01-01', '998314', 'Svc', 5000, 18, 5900, 5900, 'approved', 'IN-1', 'Maker', '2026-12-02T00:00:00Z', '2026-12-02T00:00:00Z'),
                ('b_paid', 'ten_legacy', 'Vendor A', '29AABCC1234D1Z7', '29', 'INV-3', '2026-12-03', '2027-01-02', '998314', 'Svc', 4000, 18, 4720, 4720, 'paid', 'IN-1', 'Maker', '2026-12-03T00:00:00Z', '2026-12-03T00:00:00Z');
            """
        )
        conn.commit()
        conn.close()

        # Run init_db() twice to verify idempotency
        db_mod.init_db()
        db_mod.init_db()

        conn = db_mod.get_connection()
        tables = {r["name"] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        for expected in (
            "payment_batches",
            "payment_batch_items",
            "vendor_payments",
            "payment_allocations",
            "vendor_credits",
            "tds_challans",
        ):
            self.assertIn(expected, tables)

        vendor_cols = {r["name"] for r in conn.execute('PRAGMA table_info("vendors")').fetchall()}
        for col in (
            "msme_udyam_number",
            "msme_category",
            "msme_activity",
            "msme_credit_days",
            "pan_status",
            "upi_vpa",
            "vendor_email",
            "vendor_phone",
        ):
            self.assertIn(col, vendor_cols)

        bill_cols = {r["name"] for r in conn.execute('PRAGMA table_info("bills")').fetchall()}
        for col in (
            "amount_paid",
            "credit_note_adjusted",
            "advance_adjusted",
            "balance_due",
            "payment_status",
            "acceptance_date",
            "msme_due_date",
        ):
            self.assertIn(col, bill_cols)

        rows = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM bills WHERE tenant_id='ten_legacy'").fetchall()}
        self.assertEqual(rows["b_posted"]["balance_due"], 11600.0)
        self.assertEqual(rows["b_posted"]["payment_status"], "unpaid")
        self.assertEqual(rows["b_approved"]["balance_due"], 5900.0)
        self.assertEqual(rows["b_approved"]["payment_status"], "unpaid")
        self.assertEqual(rows["b_paid"]["balance_due"], 0.0)
        self.assertEqual(rows["b_paid"]["amount_paid"], 4720.0)
        self.assertEqual(rows["b_paid"]["payment_status"], "paid")

        # Verify partial payment is not clobbered on subsequent init_db()
        conn.execute(
            "UPDATE bills SET amount_paid = 1600, balance_due = 10000, payment_status = 'partially_paid' WHERE id = 'b_posted'"
        )
        conn.commit()
        conn.close()

        db_mod.init_db()
        conn = db_mod.get_connection()
        row = conn.execute("SELECT amount_paid, balance_due, payment_status FROM bills WHERE id='b_posted'").fetchone()
        self.assertEqual(row["amount_paid"], 1600.0)
        self.assertEqual(row["balance_due"], 10000.0)
        self.assertEqual(row["payment_status"], "partially_paid")
        conn.close()

    def test_02_sync_tables_parity(self):
        db_mod.init_db()
        for tbl in (
            "payment_batches",
            "payment_batch_items",
            "vendor_payments",
            "payment_allocations",
            "vendor_credits",
            "tds_challans",
        ):
            self.assertIn(tbl, SYNC_TABLES)

        conn = db_mod.get_connection()
        for tbl in SYNC_TABLES:
            cols = {r["name"] for r in conn.execute(f'PRAGMA table_info("{tbl}")').fetchall()}
            self.assertIn("id", cols, f"Table {tbl} missing 'id' column")
        conn.close()

    def test_03_validators_ifsc_pan_udyam(self):
        self.assertEqual(validate_ifsc(" hdfc0000123 "), "HDFC0000123")
        with self.assertRaises(ValueError):
            validate_ifsc("KOTAK000031")
        with self.assertRaises(ValueError):
            validate_ifsc("HDFC1000123")

        self.assertEqual(validate_pan("aabct1234k"), "AABCT1234K")
        with self.assertRaises(ValueError):
            validate_pan("INVALID123")

        self.assertEqual(validate_udyam("udyam-mh-01-0012345"), "UDYAM-MH-01-0012345")
        with self.assertRaises(ValueError):
            validate_udyam("UDYAM-MH-1-12345")

    def test_04_compute_msme_due_date(self):
        self.assertEqual(compute_msme_due_date("2026-12-01", "Micro", "Manufacturing", 0), ("2026-12-16", True))
        self.assertEqual(compute_msme_due_date("2026-12-01", "Micro", "Manufacturing", 60), ("2027-01-15", True))
        self.assertEqual(compute_msme_due_date("2026-12-01", "Small", "Services", 30), ("2026-12-31", True))
        self.assertEqual(compute_msme_due_date("2026-12-01", "Medium", "Manufacturing", 30), (None, False))
        self.assertEqual(compute_msme_due_date("2026-12-01", "Small", "Trading", 30), (None, False))
        self.assertEqual(compute_msme_due_date("2026-12-01", "None", "Services", 15), (None, False))
        with self.assertRaises(ValueError):
            compute_msme_due_date("2026-12-01", "Micro", "Services", -5)

    def test_05_validate_payment_rail(self):
        validate_payment_rail("NEFT", 1.0)
        validate_payment_rail("RTGS", 200000.0)
        with self.assertRaises(ValueError):
            validate_payment_rail("RTGS", 199999.99)

        validate_payment_rail("IMPS", 500000.0)
        with self.assertRaises(ValueError):
            validate_payment_rail("IMPS", 500000.01)

        validate_payment_rail("UPI", 100000.0, "vendor@okhdfcbank")
        with self.assertRaises(ValueError):
            validate_payment_rail("UPI", 100000.01, "vendor@okhdfcbank")
        with self.assertRaises(ValueError):
            validate_payment_rail("UPI", 5000.0, None)
        with self.assertRaises(ValueError):
            validate_payment_rail("UPI", 5000.0, "bad-vpa")
        with self.assertRaises(ValueError):
            validate_payment_rail("NEFT", 0.0)
        with self.assertRaises(ValueError):
            validate_payment_rail("CHEQUE", 1000.0)

    def test_06_compute_tds_extended_and_206aa(self):
        r_plant = compute_tds(60000.0, "194I_PLANT", 0.0)
        self.assertTrue(r_plant["threshold_crossed"])
        self.assertEqual(r_plant["tds_rate"], 2.0)
        self.assertEqual(r_plant["tds_amount"], 1200.0)

        r_comm = compute_tds(25000.0, "194H", 0.0)
        self.assertTrue(r_comm["threshold_crossed"])
        self.assertEqual(r_comm["tds_rate"], 2.0)
        self.assertEqual(r_comm["tds_amount"], 500.0)

        # 194Q: 0.1% only on excess over Rs 50,00,000 FY
        r_194q_below = compute_tds(500000.0, "194Q", 4000000.0)
        self.assertFalse(r_194q_below["threshold_crossed"])
        self.assertEqual(r_194q_below["tds_amount"], 0.0)

        r_194q_cross = compute_tds(600000.0, "194Q", 4800000.0)
        self.assertTrue(r_194q_cross["threshold_crossed"])
        self.assertEqual(r_194q_cross["tds_rate"], 0.1)
        self.assertEqual(r_194q_cross["tds_amount"], 400.0)  # 0.1% on 4,00,000 excess

        r_194q_above = compute_tds(100000.0, "194Q", 5200000.0)
        self.assertEqual(r_194q_above["tds_amount"], 100.0)

        # Sec 206AA: 20% for standard sections, 5% for 194Q when PAN missing/inoperative
        r_206aa = compute_tds(50000.0, "194C", 0.0, pan_status="inoperative")
        self.assertEqual(r_206aa["tds_rate"], 20.0)
        self.assertEqual(r_206aa["tds_amount"], 10000.0)
        self.assertTrue(r_206aa["higher_tds_applied"])

        r_206aa_q = compute_tds(600000.0, "194Q", 4800000.0, pan_status="missing")
        self.assertEqual(r_206aa_q["tds_rate"], 5.0)
        self.assertEqual(r_206aa_q["tds_amount"], 20000.0)
        self.assertTrue(r_206aa_q["higher_tds_applied"])

    def test_07_compute_ap_aging(self):
        bills = [
            {"status": "posted", "payment_status": "unpaid", "due_date": "2026-12-20", "balance_due": 10000.0, "msme_due_date": "2026-12-15"},
            {"status": "posted", "payment_status": "partially_paid", "due_date": "2026-11-10", "balance_due": 20000.0, "msme_due_date": "2026-12-01"},
            {"status": "approved", "payment_status": "unpaid", "due_date": "2026-10-15", "balance_due": 30000.0, "msme_due_date": None},
            {"status": "posted", "payment_status": "unpaid", "due_date": "2026-08-01", "balance_due": 40000.0, "msme_due_date": "2027-01-10"},
            {"status": "paid", "payment_status": "paid", "due_date": "2026-08-01", "balance_due": 0.0, "msme_due_date": "2026-08-15"},
            {"status": "rejected", "payment_status": "unpaid", "due_date": "2026-08-01", "balance_due": 5000.0},
        ]
        aging = compute_ap_aging(bills, as_of_date="2026-12-30")
        self.assertEqual(aging["ap_total"], 100000.0)
        self.assertEqual(aging["buckets"]["0-30"], 10000.0)
        self.assertEqual(aging["buckets"]["31-60"], 20000.0)
        self.assertEqual(aging["buckets"]["61-90"], 30000.0)
        self.assertEqual(aging["buckets"]["90+"], 40000.0)
        self.assertEqual(aging["msme_overdue_total"], 30000.0)

    def test_08_match_bank_transaction_balance_due(self):
        ensure_seeded()
        conn = db_mod.get_connection()
        bill = conn.execute(
            "SELECT id, tenant_id, vendor_name, invoice_number, net_payable FROM bills WHERE tenant_id='ten_meridian' AND status='posted' LIMIT 1"
        ).fetchone()
        # Simulate partial payment of 20,000
        partial_bal = round(float(bill["net_payable"]) - 20000.0, 2)
        conn.execute(
            "UPDATE bills SET amount_paid = 20000.0, balance_due = ?, payment_status = 'partially_paid' WHERE id = ?",
            (partial_bal, bill["id"]),
        )
        conn.commit()

        match = match_bank_transaction(
            conn,
            "ten_meridian",
            {"txn_type": "DEBIT", "amount": partial_bal, "description": "NEFT TRANSFER", "utr_ref": "UTR999999"},
        )
        self.assertEqual(match["match_status"], "suggested")
        self.assertEqual(match["matched_doc_id"], bill["id"])

        # Mark bill paid and verify it is no longer matched
        conn.execute("UPDATE bills SET balance_due = 0, payment_status = 'paid' WHERE id = ?", (bill["id"],))
        conn.commit()
        nomatch = match_bank_transaction(
            conn,
            "ten_meridian",
            {"txn_type": "DEBIT", "amount": partial_bal, "description": "NEFT TRANSFER", "utr_ref": "UTR999999"},
        )
        self.assertEqual(nomatch["match_status"], "unmatched")
        conn.close()

    def test_09_seed_m1_defaults(self):
        ensure_seeded()
        conn = db_mod.get_connection()
        adv_acc = conn.execute(
            "SELECT code, name, type FROM accounts WHERE tenant_id='ten_meridian' AND code='1150'"
        ).fetchone()
        self.assertIsNotNone(adv_acc)
        self.assertEqual(adv_acc["name"], "Vendor Advances")
        self.assertEqual(adv_acc["type"], "Asset")

        vendors = conn.execute("SELECT * FROM vendors WHERE tenant_id='ten_meridian'").fetchall()
        self.assertEqual(len(vendors), 4)
        for v in vendors:
            validate_ifsc(v["bank_ifsc"])
            validate_pan(v["pan"])
            if v["msme_udyam_number"]:
                validate_udyam(v["msme_udyam_number"])

        bills = conn.execute("SELECT * FROM bills WHERE tenant_id='ten_meridian'").fetchall()
        self.assertEqual(len(bills), 4)
        for b in bills:
            self.assertEqual(b["balance_due"], b["net_payable"])
            self.assertEqual(b["payment_status"], "unpaid")
            self.assertEqual(b["acceptance_date"], b["invoice_date"])
        conn.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
