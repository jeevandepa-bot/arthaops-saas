# ArthaOps Vendor Payments Management — E2E Test Infrastructure (`TEST_INFRA.md`)

## 1. Philosophy: Opaque-Box, Requirement-Driven Testing
- **Opaque-Box Discipline**: All tests under `tests/e2e/test_tier*.py` interact **exclusively** over HTTP (`urllib.request`) with a live FastAPI/Uvicorn instance backed by an isolated temporary SQLite database (`ARTHAOPS_DB_PATH`).
- **Zero White-Box Coupling**: `test_tier*.py` files **never** import `backend.db`, `backend.rules`, `backend.exports`, or `backend.main` directly. Assertions are made solely against HTTP status codes, response headers, JSON payloads, CSV/XML export bodies, and static frontend assets (`GET /`, `GET /static/app.js`, `GET /static/styles.css`).
- **Authoritative Oracle**: Expected behaviors and outputs are derived directly from `PROJECT.md` (Interface Contracts & Feature Inventory) and Indian statutory/banking specifications (`IN-GST-TDS-2026.1` in `.agents/teamwork/teamwork_preview_spec_miner_survey_1/handoff.md`), including:
  - GSTIN mod-36 checksum & state codes (`01`–`38`, `97`, `99`), PAN (`^[A-Z]{5}[0-9]{4}[A-Z]$`), IFSC (`^[A-Z]{4}0[A-Z0-9]{6}$`), Udyam (`UDYAM-[A-Z]{2}-\d{2}-\d{7}`)
  - Finance Act 2025 / Income-tax Act TDS rules (`194C`, `194C_IND`, `194J_TECH`, `194J_PROF`, `194I`, `194I_PLANT`, `194H`, `194Q`, Sec `206AA`)
  - MSME Section 43B(h) / MSMED Act Section 15 (15-day default, 45-day max cap for Micro/Small Manufacturing & Services)
  - RBI payment rail limits (`NEFT`, `RTGS >= ₹2,00,000`, `IMPS <= ₹5,00,000`, `UPI <= ₹1,00,000` + VPA)
  - Double-entry GL invariants (`SUM(debit) == SUM(credit)`), Maker-Checker separation, `BENEFICIARY_CHANGED` hard gate, and MCA Rule 3(1) audit trail.

## 2. Test Architecture
- **Framework**: Python standard library `unittest` + `urllib.request` + `csv` + `xml.etree.ElementTree`.
- **Live Server Harness (`tests/e2e/harness.py`)**:
  - `E2ETestCase(unittest.TestCase)` sets `ARTHAOPS_DB_PATH` inside a fresh `tempfile.TemporaryDirectory` per test class (or isolated tenant per test method via `POST /api/tenants`), binds `uvicorn.Server` on an ephemeral `127.0.0.1:<port>`, polls `GET /api/health` until ready, and shuts down cleanly in `tearDownClass`.
  - Pure-Python `make_gstin()` helper implements the public mod-36 GSTIN check-digit algorithm without touching `backend/rules.py`.
  - HTTP helpers: `get_json()`, `post_json()`, `get_text()`, `post_multipart()`, `sign_razorpayx_webhook()`.
- **Directory Layout**:
  ```
  tests/e2e/
  ├── __init__.py
  ├── harness.py                 # Isolated live uvicorn server + HTTP/GSTIN helpers
  ├── test_tier1_features.py     # Tier 1: Per-feature functional & frontend contract tests (>= 5 per feature)
  ├── test_tier2_boundaries.py   # Tier 2: Boundary, threshold, concurrency & negative control tests
  ├── test_tier3_combinations.py # Tier 3: Cross-feature pairwise integration chains
  └── test_tier4_workflows.py    # Tier 4: Realistic Indian SME / CA end-to-end monthly AP close workflows
  ```

## 3. Feature Inventory to Tier Mapping
| Feature # | Feature (`PROJECT.md`) | Tier 1 (Core) | Tier 2 (Boundaries) | Tier 3 (Combinations) | Tier 4 (Workflows) |
|---|---|---|---|---|---|
| 1 | GSTIN, PAN & IFSC Validation | `test_f01_*` (5+) | Invalid checksums/IFSC/PAN | Vendor onboard -> bill | SME Onboarding & Close |
| 2 | MSME Udyam & Sec 43B(h) | `test_f02_*` (5+) | 45-day cap, FY-end boundary | MSME + AP Aging | MSME 43B(h) Year-End Close |
| 3 | Extended TDS (194I_PLANT, 194H, 194Q, 206AA) | `test_f03_*` (5+) | 206AA 20%/5%, 50L 194Q | TDS + Credit Note + 26Q | CA Quarterly 26Q & Challan |
| 4 | Payment Schema & Bill Lifecycle | `test_f04_*` (5+) | Draft/Rejected bill pay block | Bill post -> partial -> paid | Full AP Lifecycle |
| 5 | RBI Payment Rail & Bank Match | `test_f05_*` (5+) | RTGS <2L, IMPS >5L, UPI >1L | Batch -> CSV -> Recon | Multi-Rail Treasury Run |
| 6 | Beneficiary Hard Gate (Incl. Posted) | `test_f06_*` (5+) | Unverified block on posted/batch | Bank change -> verify -> pay | Fraud-Control Maker-Checker |
| 7 | Direct Partial/Full & Multi-Bill Settlement | `test_f07_*` (5+) | Overpayment, active-batch lock | Direct pay + GL + Tally | Multi-Bill Vendor Settlement |
| 8 | Vendor Credit Notes & Advances | `test_f08_*` (5+) | Over-apply credit note | CN + Partial Pay + Tally | Advance & CN Reconciliation |
| 9 | Payment Batches Maker-Checker Lifecycle | `test_f09_*` (5+) | Maker == Checker, Failed/Reversed | Batch -> HDFC CSV -> UTR | Weekly Maker-Checker Run |
| 10 | AP Aging & MSME 43B(h) Endpoints | `test_f10_*` (5+) | Empty/0-balance aging | Settlement -> Aging drop | CA Monthly AP Review |
| 11 | TDS Payable & Challan (ITNS 281) + 26Q | `test_f11_*` (5+) | Invalid BSR/Serial, dup challan | Bill TDS -> Challan -> 26Q | Monthly TDS Deposit Close |
| 12 | Bank Bulk Payout CSV & Tally Payment XML | `test_f12_*` (5+) | Unapproved batch export 409 | Batch + Challan -> Tally XML | Bank Upload + Tally Sync |
| 13 | Frontend: Vendor Bank Field & Edit Bank UI | `test_f13_*` (5+) | — | Static contract + API | — |
| 14 | Frontend: Dedicated Vendor Payments View | `test_f14_*` (5+) | — | Static contract + API | — |
| 15 | Frontend: Bills & CA Export Enhancements | `test_f15_*` (5+) | — | Static contract + API | — |

## 4. Running the Suite
```bash
# Discover & run all E2E tiers
python3 -m unittest discover -s tests/e2e -p "test_*.py" -v

# Run individual tiers
python3 -m unittest tests/e2e/test_tier1_features.py -v
python3 -m unittest tests/e2e/test_tier2_boundaries.py -v
python3 -m unittest tests/e2e/test_tier3_combinations.py -v
python3 -m unittest tests/e2e/test_tier4_workflows.py -v
```
