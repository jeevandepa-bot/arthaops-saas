# Project: ArthaOps Vendor Payments Management

## Architecture
- **Backend**: FastAPI (`backend/main.py`) + SQLite WAL (`backend/db.py`) with automatic Firestore Enterprise sync (`backend/firestore_sync.py`, `SYNC_TABLES`), deterministic Indian GST/TDS/Banking rules (`backend/rules.py`), and statutory/bank exports (`backend/exports.py`).
- **Frontend**: Zero-build Vanilla HTML5/CSS3/ES6 SPA (`frontend/index.html`, `frontend/styles.css`, `frontend/app.js`) served at `/` and `/static/*` locally, and proxied via `netlify.toml` to Cloud Run in production.
- **Core Accounting Invariants**:
  - Every financial settlement (`PAYMENT`, `JOURNAL` credit/advance adjustment, `REVERSAL` on payout return) posts via `post_balanced_voucher()` (`SUM(debit) == SUM(credit)`) with unique `idempotency_key` and immutable `audit_log` (MCA Rule 3(1)).
  - `BENEFICIARY_CHANGED` hard gate (`beneficiary_verified == 1` and `beneficiary_reapproval_required == 0`) enforced at bill `approve-post`, payment batch creation/approval, direct payment, and bank payout export.
  - Every new SQLite table uses string `id` primary keys and is registered in `SYNC_TABLES` (`backend/firestore_sync.py`).

## Code Layout
- `backend/db.py` — SQLite schema, idempotent migrations, immutability triggers, `post_balanced_voucher()`, `write_audit()`
- `backend/firestore_sync.py` — `SYNC_TABLES` and Firestore Enterprise hydration/push
- `backend/rules.py` — GSTIN/PAN/IFSC/Udyam validators, TDS rules (194C/194J/194I/194H/194Q + 206AA), RBI rail limits, MSME 43B(h) due dates, AP aging, bank matching
- `backend/seed.py` — COA (`1010`, `1150`, `2010`, `2200`, etc.) and 3 demo tenants with vendor/bill/payment/challan seed data
- `backend/exports.py` — TallyPrime XML, Purchase Register CSV, TDS Payable CSV, Form 26Q CSV, Bank Bulk Payout CSV (`GENERIC_CSV`, `HDFC_ENET`, `ICICI_CIB`, `SBI_CMP`), MCA Audit Log CSV
- `backend/main.py` — FastAPI routes, Pydantic models, RazorpayX webhook handler, static frontend serving
- `frontend/index.html` — App shell, navigation views (`#view-payments`, `#view-parties`, `#view-bills`, `#view-exports`, etc.), `<dialog closedby="any">` modals
- `frontend/styles.css` — Light/dark CSS variables, responsive grid, container-query `.table-wrapper`
- `frontend/app.js` — IIFE state, `api()` wrapper, SVG charts, view renderers, delegated event handlers
- `tests/test_api.py` — `unittest` + live `uvicorn.Server` integration test suite (`python3 tests/test_api.py`)

## Feature Inventory
| # | Feature | Description | Milestone | Source |
|---|---------|-------------|-----------|--------|
| 1 | GSTIN, PAN & IFSC Validation | Validate 15-char GSTIN, 10-char PAN, 11-char IFSC (`^[A-Z]{4}0[A-Z0-9]{6}$`), and entity type detection | M1 | Spec Miner #1, #2 |
| 2 | MSME Udyam & Sec 43B(h) Model & Rules | `vendors` Udyam/category/activity/credit_days + `bills` `acceptance_date`/`msme_due_date` + 15/45-day calculator | M1 | Spec Miner #4 |
| 3 | Extended TDS Rules (194I_PLANT, 194H, 194Q, 206AA) | Add `194I_PLANT` (2%), `194H` (2%, ₹20k), `194Q` (0.1%, >₹50L), and Sec 206AA (20% / 5% for missing/inoperative PAN) | M1 | Spec Miner #9, #10 |
| 4 | Payment Schema & Firestore Sync | Add `bills.amount_paid`/`balance_due`/`payment_status`, `payment_batches`, `payment_batch_items`, `vendor_payments`, `payment_allocations`, `vendor_credits`, `tds_challans` + `SYNC_TABLES` | M1 | Backend Explorer #1, #2; Spec Miner #5 |
| 5 | RBI Payment Rail & Match Rules | Validate `NEFT`, `RTGS` (>= ₹2L), `IMPS` (<= ₹5L), `UPI` (<= ₹1L + VPA); update `match_bank_transaction()` for `partially_paid` | M1 | Spec Miner #14; Backend Explorer #2 |
| 6 | Beneficiary Hard Gate (Incl. Posted Bills) | Extend `BENEFICIARY_CHANGED` gate on `bank-details` update to block payment on already-`posted` bills until `verify-beneficiary` | M2 | Backend Explorer #4; Spec Miner #3 |
| 7 | Direct Partial/Full & Multi-Bill Settlement | `POST /api/payments/vendors` atomic allocation across 1..N bills of a vendor, active-batch reservation check, `PAYMENT` voucher, update `fy_paid_cumulative` | M2 | Backend Explorer #1, #2, #5; Spec Miner #6 |
| 8 | Vendor Credit Notes & Advances | `GET/POST /api/vendor-credits` and `POST /api/vendor-credits/{id}/apply` (`JOURNAL` voucher `Dr 2010 / Cr 1150`) | M2 | Spec Miner #7 |
| 9 | Payment Batches Maker-Checker Lifecycle | `DRAFT -> SCHEDULED -> APPROVED -> PROCESSING -> PAID/FAILED/REVERSED`, `approver_id != creator_id`, UTR capture, bank recon, RazorpayX webhook (`payout.processed`/`failed`/`reversed`) | M2 | Backend Explorer #3, #9; Spec Miner #13, #15 |
| 10 | AP Aging & MSME 43B(h) Endpoints | `GET /api/payables/aging` + `ap_buckets` & `msme_at_risk` in `GET /api/dashboard` + `GET /api/vendors/{id}/summary` | M2 | Backend Explorer #8; Spec Miner #8 |
| 11 | TDS Payable & Challan (ITNS 281) + 26Q API | `GET /api/tds/summary`, `GET/POST /api/tds/challans` (`Dr 2200 / Cr 1010`), sync `compliance_tasks`, `GET /api/exports/tds-26q-csv` | M2 | Backend Explorer #7; Spec Miner #11, #12 |
| 12 | Bank Bulk Payout CSV & Tally Payment XML | `GET /api/exports/payout-batch-csv` (`GENERIC_CSV`, `HDFC_ENET`, `ICICI_CIB`, `SBI_CMP`) + TallyPrime `PAYMENT`/`JOURNAL` XML | M2 | Backend Explorer #5; Spec Miner #16, #17 |
| 13 | Fix Vendor Bank Field Bug & Edit Bank UI | Align `app.js` to `bank_account_masked`/`bank_ifsc`, add `Edit Bank Details` modal (`POST /api/vendors/{id}/bank-details`) + MSME/PAN/UPI fields | M3 | Frontend Explorer #1, #2 |
| 14 | Dedicated Vendor Payments View (`#view-payments`) | AP Aging KPIs & SVG chart, Payment Batch Builder (multi-bill, partial/full, mode), Direct AP Payment modal, TDS Challan Tracker, Payment Lifecycle & UTR table | M3 | Frontend Explorer #3, #4 |
| 15 | Bills & CA Export Center Enhancements | `Pay Bill` action + `balance_due`/`payment_status`/MSME badges in `#view-bills`; Bank Payout CSV & Form 26Q CSV in `#view-exports` | M3 | Frontend Explorer #3, #4 |
| 16 | E2E Test Suite Pass (Tiers 1-4) & Tier 5 Hardening | Pass 100% of requirement-driven E2E tests (Tiers 1-4) + adversarial Tier-5 coverage hardening | M4 | Project Pattern Dual Track |
| 17 | OCRia-nano Invoice Parsing (Frontend + Backend Fallback) | Dynamic browser OCRia-nano / LiteParse import with fallback to `/api/bills/upload-file` + `/api/bills/parse-ocr`, OCR engine badge & confidence score, no heavy `./vendor` wheels | M3 | User Update 2026-12-30 |
| 18 | Auto Expense Categorization -> Entry Posting | Deterministic HSN/SAC + vendor/description keyword COA suggestion (`5010`–`5050`), `bills.expense_account_code` persistence, Maker/Checker override UI, used in `approve-post` `PURCHASE` voucher | M3 | User Update 2026-12-30 |
| 19 | Vendor Payment Reminders (Due & MSME 43B(h)) | Overdue, due-in-7-days, & MSME 43B(h) at-risk payable reminders on Overview & Vendor Payments, 1-click Schedule/Add to Payout Batch, WhatsApp/Email reminder/advice templates | M3 | User Update 2026-12-30 |

## Milestones
| # | Name | Scope | Dependencies | Status |
|---|------|-------|-------------|--------|
| M1 | Schema, Rules & Seed Foundation | `backend/db.py`, `backend/rules.py`, `backend/firestore_sync.py`, `backend/seed.py`, core unit tests | none | DONE |
| M2 | AP Payments, Batches, TDS & Exports API | `backend/main.py`, `backend/exports.py`, API integration tests | M1 | IN_PROGRESS |
| M3 | Frontend Vendor Payments, OCRia-nano, Auto-Categorization & Reminders | `backend/db.py`/`rules.py`/`main.py` (categorization + reminders API) + `frontend/index.html`, `frontend/styles.css`, `frontend/app.js` + E2E test updates | M2 | PLANNED |
| M4 | Final Milestone (E2E Tiers 1-4 + Tier 5) | Pass `TEST_READY.md` Tiers 1-4 (incl. Features 17-19) + Tier 5 adversarial hardening | M3, TEST_READY.md | PLANNED |

## Interface Contracts

### `backend/db.py` & `backend/firestore_sync.py` ↔ `backend/main.py`
- New tables (all with `id TEXT PRIMARY KEY`, `tenant_id TEXT NOT NULL`, added to `SYNC_TABLES`):
  - `payment_batches`: `id, tenant_id, batch_number, scheduled_date, payment_mode, bank_account_code, status ('DRAFT'|'SCHEDULED'|'APPROVED'|'PROCESSING'|'PAID'|'FAILED'|'REVERSED'), total_amount, item_count, creator_id, approver_id, approved_at, executed_at, notes, created_at`
  - `payment_batch_items`: `id, tenant_id, batch_id, vendor_id, bill_id, amount, payment_mode, status ('PENDING'|'PAID'|'FAILED'|'REVERSED'), utr_ref, voucher_id, error_reason, created_at`
  - `vendor_payments`: `id, tenant_id, vendor_id, payment_date, payment_mode, total_amount, utr_ref, batch_id, voucher_id, status ('settled'|'failed'|'reversed'), idempotency_key, notes, created_at`
  - `payment_allocations`: `id, tenant_id, payment_id, bill_id, amount_allocated, created_at`
  - `vendor_credits`: `id, tenant_id, vendor_id, credit_type ('ADVANCE'|'CREDIT_NOTE'), reference_number, credit_date, total_amount, amount_applied, status ('open'|'partially_applied'|'applied'), voucher_id, notes, created_at`
  - `tds_challans`: `id, tenant_id, tax_period, fy, quarter, tds_section, bsr_code, challan_serial_no, deposit_date, tds_amount, interest_amount, late_fee_amount, total_amount, utr_ref, voucher_id, idempotency_key, created_at`
- `bills` additions (via idempotent `ALTER TABLE` / migration in `init_db()`):
  - `amount_paid REAL NOT NULL DEFAULT 0`
  - `credit_note_adjusted REAL NOT NULL DEFAULT 0`
  - `advance_adjusted REAL NOT NULL DEFAULT 0`
  - `balance_due REAL NOT NULL DEFAULT 0` (backfilled to `max(0, net_payable - amount_paid)` for non-paid bills, `0` for `paid` bills)
  - `payment_status TEXT NOT NULL DEFAULT 'unpaid'` (`'unpaid'|'partially_paid'|'paid'`)
  - `acceptance_date TEXT`
  - `msme_due_date TEXT`
- `vendors` additions:
  - `msme_udyam_number TEXT`, `msme_category TEXT DEFAULT 'None'`, `msme_activity TEXT`, `msme_credit_days INTEGER DEFAULT 15`, `pan_status TEXT DEFAULT 'valid'`, `upi_vpa TEXT`, `vendor_email TEXT`, `vendor_phone TEXT`

### `backend/rules.py` ↔ `backend/main.py`
- `validate_ifsc(ifsc: str) -> str`
- `validate_pan(pan: str) -> str`
- `validate_udyam(udyam: str) -> str`
- `compute_msme_due_date(acceptance_date: str, msme_category: str, msme_activity: str, agreed_days: int = 15) -> tuple[str | None, bool]`
- `validate_payment_rail(mode: str, amount: float, upi_vpa: str | None = None) -> None` (raises `ValueError` on `RTGS < 200000`, `IMPS > 500000`, `UPI > 100000` or missing VPA)
- `compute_tds(taxable_amount: float, section: str, fy_cumulative_paid: float = 0.0, pan_status: str = "valid") -> dict`
- `compute_ap_aging(bills: list[dict], as_of_date: str | None = None) -> dict`

### `backend/main.py` ↔ `frontend/app.js`
- `GET /api/vendors`, `POST /api/vendors`, `POST /api/vendors/{id}/bank-details`, `POST /api/vendors/{id}/verify-beneficiary`, `GET /api/vendors/{id}/summary`
- `GET /api/bills`, `POST /api/bills`, `POST /api/bills/{id}/approve-post`, `POST /api/bills/{id}/reject`
- `GET /api/payments/vendors`, `POST /api/payments/vendors`
- `GET /api/vendor-credits`, `POST /api/vendor-credits`, `POST /api/vendor-credits/{id}/apply`
- `GET /api/payment-batches`, `POST /api/payment-batches`, `POST /api/payment-batches/{id}/schedule`, `POST /api/payment-batches/{id}/approve`, `POST /api/payment-batches/{id}/execute`, `POST /api/payment-batches/{id}/fail-or-reverse`
- `GET /api/payables/aging`, `GET /api/dashboard` (includes `ap_buckets`, `msme_overdue_total`)
- `GET /api/tds/summary`, `GET /api/tds/challans`, `POST /api/tds/challans`
- `GET /api/exports/payout-batch-csv`, `GET /api/exports/tds-26q-csv`, `GET /api/exports/tally-xml`
