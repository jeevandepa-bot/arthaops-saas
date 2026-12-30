# ArthaOps — Indian Financial Automation SaaS

Production-ready, integration-ready FastAPI + SQLite + vanilla HTML/CSS/JS SaaS implementing the exception-driven workflow, accounting controls, and CA-first distribution loop for Indian SMEs and CA firms.

## What Is Built

1. **Multi-Tenant CA Workspace & Onboarding** (`backend/seed.py`, `backend/main.py`)
   - Three pre-seeded Indian B2B service firms (`Meridian Tech Solutions Pvt Ltd`, `Vayu Cloud Advisory LLP`, `Kaveri Digital Studio Pvt Ltd`) plus live onboarding via `POST /api/tenants` (initializes standard Indian Chart of Accounts, starter compliance tasks, default provider integrations, and optional opening balance voucher).
   - Every table and API endpoint enforces strict `tenant_id` scoping.

2. **Bill Intake, Real File Uploads & Deterministic Controls** (`backend/rules.py`)
   - Paste email/PDF text (`POST /api/bills/parse-ocr`) or upload real `.txt`, `.csv`, or `.pdf` files (`POST /api/bills/upload-file`, 5 MB limit).
   - Deterministic rule engine (`IN-GST-TDS-2026.1`) enforces:
     - Full Indian state/UT codes (`01`–`38`, `97`, `99`) + official GSTIN **mod-36 checksum** validation.
     - CGST+SGST vs IGST place-of-supply split.
     - Finance Act 2025 **TDS** defaults (`194I` ₹50,000/month rent threshold, `194C`/`194C_IND` ₹30,000 single-bill / ₹1,00,000 annual aggregate, `194J_TECH` / `194J_PROF` ₹50,000).
     - Exact & fuzzy **duplicate detection**, high-value maker-checker gates, and **hard beneficiary re-approval gate** (`BENEFICIARY_CHANGED` blocks `approve-post` until Checker verifies).

3. **Vendor & Customer Master + AR Collections**
   - `GET/POST /api/vendors`, `POST /api/vendors/{id}/bank-details` (masks account, sets `beneficiary_verified=0`, flags open bills, logs MCA Edit Log), `POST /api/vendors/{id}/verify-beneficiary`, `GET/POST /api/customers`.
   - Sales invoicing validates `customer_gstin` checksum and logs `SALES_INVOICE_CREATED`.
   - Record manual payments (`POST /api/invoices/{id}/record-payment` posting balanced `RECEIPT` vouchers) and generate ready-to-send **WhatsApp / Email** payment reminders (`GET /api/invoices/{id}/reminder-template`).

4. **Immutable Double-Entry Ledger & MCA Rule 3(1) Edit Log** (`backend/db.py`)
   - SQLite triggers (`prevent_voucher_delete`, `prevent_voucher_financial_update`, `prevent_ledger_update`, `prevent_ledger_delete`, `prevent_audit_update`, `prevent_audit_delete`) protect posted vouchers, ledger entries, and the append-only MCA Rule 3(1) Edit Log.
   - Every voucher enforces `SUM(debit) == SUM(credit)` inside a transaction and uses unique `idempotency_key`s. Corrections use offsetting **Reversal Vouchers**.
   - **Production note**: Configure 8-year statutory retention and daily India-region backups per MCA Rule 3(5) when deploying to production infrastructure.

5. **Bank CSV Upload & Deterministic Reconciliation**
   - Real multipart CSV upload (`POST /api/bank-transactions/upload-csv`, UTF-8 BOM safe) and backward-compatible JSON paste (`POST /api/bank-transactions/import-csv`).
   - Settlement vouchers (`PAYMENT` / `RECEIPT`) are posted only upon explicit confirmation.

6. **GST IMS & Statutory Compliance Console**
   - Per GSTN advisory (Oct 2025): recompute **GSTR-2B** after IMS action changes before **GSTR-3B** filing.
   - Blocks holding a Credit Note `Pending` for more than 1 tax period (unactioned CNs past the deadline become deemed accepted).

7. **Integrations / Ready-to-Link API & RazorpayX Webhook**
   - `GET /api/integrations` and `POST /api/integrations/{key}` store per-tenant config for **TallyPrime Connector**, **GSP / GSTN IMS**, **RazorpayX Payouts & Webhooks**, **WhatsApp Business API**, and **OCR Engine**.
   - Raw secrets are **never** stored in plaintext or returned in GET responses (only `secret_hint` + SHA-256 digest).
   - `POST /api/webhooks/razorpayx` verifies `X-Razorpay-Signature` via HMAC-SHA256 (`hmac.compare_digest`) using `RAZORPAYX_WEBHOOK_SECRET` and deduplicates retries atomically in `webhook_events`.

8. **CA Export Center** (`backend/exports.py`)
   - **TallyPrime XML** (`<ENVELOPE>` with deterministic `<GUID>`, `<REMOTEID>`, `<EFFECTIVEDATE>`, and `<PARTYLEDGERNAME>` to prevent duplicate imports on re-upload), **Purchase Register CSV**, **TDS Payable CSV**, and **MCA Edit Log CSV**.

9. **Health & Security Headers**
   - `GET /api/health` readiness endpoint and response security headers (`X-Content-Type-Options: nosniff`, `Referrer-Policy: strict-origin-when-cross-origin`, `X-Frame-Options: SAMEORIGIN`).

## Run Locally

```bash
cd /home/antigravity/arthaops
uvicorn backend.main:app --host 0.0.0.0 --port 8000
```

## Run Automated Tests

```bash
cd /home/antigravity/arthaops
python3 tests/test_api.py
```
