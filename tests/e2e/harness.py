"""
Opaque-box live-server test harness for ArthaOps E2E tests.

Starts an isolated uvicorn.Server backed by a temporary SQLite database
(`ARTHAOPS_DB_PATH`) and communicates exclusively over HTTP (`urllib.request`).
"""

import hashlib
import hmac
import json
import os
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

WEBHOOK_SECRET = "e2e_test_rzpx_secret_98765"
_GSTIN_CHARSET = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"


def find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def compute_gstin_check_char(prefix14: str) -> str:
    """Pure mod-36 GSTIN check character calculation (no backend imports)."""
    factor = 2
    total = 0
    for ch in reversed(prefix14.upper()):
        code = _GSTIN_CHARSET.index(ch)
        prod = code * factor
        total += (prod // 36) + (prod % 36)
        factor = 1 if factor == 2 else 2
    rem = total % 36
    return _GSTIN_CHARSET[(36 - rem) % 36]


def make_gstin(state: str = "29", pan: str = "AABCT1234K", entity: str = "1") -> str:
    prefix = f"{state}{pan.upper()}{entity}Z"
    return prefix + compute_gstin_check_char(prefix)


def unique_pan(prefix: str = "AABCT", suffix: str = "K") -> str:
    digits = f"{uuid.uuid4().int % 9000 + 1000}"
    return f"{prefix}{digits}{suffix}"


class E2ETestCase(unittest.TestCase):
    """Base TestCase managing an isolated live uvicorn HTTP server per test class."""

    _tmp_dir: Optional[tempfile.TemporaryDirectory] = None
    _server = None
    _thread: Optional[threading.Thread] = None
    base_url: str = ""

    @classmethod
    def setUpClass(cls) -> None:
        cls._tmp_dir = tempfile.TemporaryDirectory(prefix="arthaops_e2e_")
        db_path = os.path.join(cls._tmp_dir.name, "e2e_arthaops.db")
        os.environ["ARTHAOPS_DB_PATH"] = db_path
        os.environ["RAZORPAYX_WEBHOOK_SECRET"] = WEBHOOK_SECRET

        import uvicorn

        port = find_free_port()
        cls.base_url = f"http://127.0.0.1:{port}"
        config = uvicorn.Config(
            "backend.main:app",
            host="127.0.0.1",
            port=port,
            log_level="warning",
        )
        cls._server = uvicorn.Server(config)
        cls._thread = threading.Thread(target=cls._server.run, daemon=True)
        cls._thread.start()

        for _ in range(80):
            try:
                with urllib.request.urlopen(f"{cls.base_url}/api/health", timeout=1) as resp:
                    if resp.status == 200:
                        break
            except Exception:
                time.sleep(0.1)
        else:
            raise RuntimeError("E2E uvicorn server failed to become healthy within 8s.")

    @classmethod
    def tearDownClass(cls) -> None:
        if cls._server is not None:
            cls._server.should_exit = True
        if cls._thread is not None:
            cls._thread.join(timeout=5)
        if cls._tmp_dir is not None:
            cls._tmp_dir.cleanup()

    def request(
        self,
        method: str,
        path: str,
        data: Any = None,
        headers: Optional[Dict[str, str]] = None,
        raw_bytes: Optional[bytes] = None,
        params: Optional[Dict[str, Any]] = None,
    ) -> Tuple[int, Any, Any]:
        url = f"{self.base_url}{path}"
        if params:
            clean = {k: v for k, v in params.items() if v is not None}
            if clean:
                url = f"{url}?{urllib.parse.urlencode(clean)}"

        hdrs = dict(headers or {})
        body: Optional[bytes] = None
        if raw_bytes is not None:
            body = raw_bytes
        elif data is not None:
            body = json.dumps(data).encode("utf-8")
            hdrs.setdefault("Content-Type", "application/json")

        req = urllib.request.Request(url, data=body, headers=hdrs, method=method)
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                raw = resp.read()
                ctype = resp.headers.get("Content-Type", "")
                parsed = (
                    json.loads(raw.decode("utf-8"))
                    if "application/json" in ctype
                    else raw.decode("utf-8")
                )
                return resp.status, resp.headers, parsed
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            ctype = exc.headers.get("Content-Type", "")
            try:
                parsed = (
                    json.loads(raw.decode("utf-8"))
                    if "application/json" in ctype
                    else raw.decode("utf-8")
                )
            except Exception:
                parsed = raw.decode("utf-8", errors="replace")
            return exc.code, exc.headers, parsed

    def get_json(self, path: str, params: Optional[Dict[str, Any]] = None) -> Tuple[int, Any]:
        status, _, body = self.request("GET", path, params=params)
        return status, body

    def post_json(
        self,
        path: str,
        data: Any = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> Tuple[int, Any]:
        status, _, body = self.request("POST", path, data=data, headers=headers)
        return status, body

    def get_text(
        self, path: str, params: Optional[Dict[str, Any]] = None
    ) -> Tuple[int, Any, str]:
        status, hdrs, body = self.request("GET", path, params=params)
        return status, hdrs, body if isinstance(body, str) else json.dumps(body)

    def post_multipart(
        self,
        path: str,
        fields: Dict[str, str],
        file_field: str,
        filename: str,
        file_bytes: bytes,
        content_type: str = "text/plain",
    ) -> Tuple[int, Any]:
        boundary = f"----ArthaOpsE2E{uuid.uuid4().hex}"
        parts = []
        for k, v in fields.items():
            parts.append(
                (
                    f"--{boundary}\r\n"
                    f'Content-Disposition: form-data; name="{k}"\r\n\r\n'
                    f"{v}\r\n"
                ).encode("utf-8")
            )
        parts.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'
                f"Content-Type: {content_type}\r\n\r\n"
            ).encode("utf-8")
            + file_bytes
            + b"\r\n"
        )
        parts.append(f"--{boundary}--\r\n".encode("utf-8"))
        status, _, body = self.request(
            "POST",
            path,
            raw_bytes=b"".join(parts),
            headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        )
        return status, body

    @staticmethod
    def sign_razorpayx_webhook(
        payload: Dict[str, Any], secret: str = WEBHOOK_SECRET
    ) -> Tuple[bytes, str]:
        raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
        sig = hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()
        return raw, sig

    def create_tenant(
        self,
        name: Optional[str] = None,
        state: str = "29",
        opening_bank_balance: float = 5000000.0,
    ) -> Dict[str, Any]:
        pan = unique_pan("AABCE", "M")
        gstin = make_gstin(state=state, pan=pan)
        status, body = self.post_json(
            "/api/tenants",
            {
                "name": name or f"E2E Tenant {pan}",
                "gstin": gstin,
                "pan": pan,
                "opening_bank_balance": opening_bank_balance,
            },
        )
        self.assertIn(status, (200, 201), f"Tenant creation failed: {status} {body}")
        return body.get("tenant", body)

    def create_vendor(
        self,
        tenant_id: str,
        name: Optional[str] = None,
        state: str = "29",
        pan_prefix: str = "AABCV",
        default_tds_section: str = "194C",
        bank_account_number: str = "112233445566",
        bank_ifsc: str = "HDFC0001234",
        **extra: Any,
    ) -> Dict[str, Any]:
        pan = extra.pop("pan", None) or unique_pan(pan_prefix, "R")
        gstin = extra.pop("gstin", None) or make_gstin(state=state, pan=pan)
        payload: Dict[str, Any] = {
            "tenant_id": tenant_id,
            "name": name or f"Vendor {pan}",
            "gstin": gstin,
            "pan": pan,
            "default_tds_section": default_tds_section,
            "bank_account_number": bank_account_number,
            "bank_ifsc": bank_ifsc,
            "actor": "Rohan Mehta (Maker)",
        }
        payload.update(extra)
        status, body = self.post_json("/api/vendors", payload)
        self.assertIn(status, (200, 201), f"Vendor creation failed: {status} {body}")
        return body.get("vendor", body)

    def create_and_post_bill(
        self,
        tenant_id: str,
        vendor: Dict[str, Any],
        taxable_amount: float = 100000.0,
        gst_rate: float = 18.0,
        tds_section: Optional[str] = None,
        invoice_number: Optional[str] = None,
        invoice_date: str = "2026-12-10",
        due_date: str = "2026-12-25",
        acceptance_date: Optional[str] = None,
    ) -> Dict[str, Any]:
        inv_no = invoice_number or f"INV-{uuid.uuid4().hex[:8].upper()}"
        payload: Dict[str, Any] = {
            "tenant_id": tenant_id,
            "vendor_name": vendor["name"],
            "vendor_gstin": vendor["gstin"],
            "invoice_number": inv_no,
            "invoice_date": invoice_date,
            "due_date": due_date,
            "hsn_sac": "998314",
            "description": f"E2E service bill {inv_no}",
            "taxable_amount": taxable_amount,
            "gst_rate": gst_rate,
            "tds_section": tds_section or vendor.get("default_tds_section", "NONE"),
            "maker_id": "Rohan Mehta (Maker)",
        }
        if acceptance_date:
            payload["acceptance_date"] = acceptance_date

        status, body = self.post_json("/api/bills", payload)
        self.assertIn(status, (200, 201), f"Bill creation failed: {status} {body}")
        bill = body.get("bill", body)

        status2, body2 = self.post_json(
            f"/api/bills/{bill['id']}/approve-post",
            {
                "actor": "Priya Nair (Checker)",
                "actor_role": "Checker",
                "idempotency_key": f"post-{bill['id']}",
            },
        )
        self.assertEqual(status2, 200, f"Bill approve-post failed: {status2} {body2}")
        return body2.get("bill", body2)

    def assert_voucher_balanced(self, voucher: Dict[str, Any]) -> None:
        total_dr = float(voucher.get("total_debit", 0))
        total_cr = float(voucher.get("total_credit", 0))
        self.assertGreater(total_dr, 0)
        self.assertAlmostEqual(total_dr, total_cr, places=2)
        entries = voucher.get("entries", [])
        if entries:
            sum_dr = sum(float(e.get("debit", 0)) for e in entries)
            sum_cr = sum(float(e.get("credit", 0)) for e in entries)
            self.assertAlmostEqual(sum_dr, total_dr, places=2)
            self.assertAlmostEqual(sum_cr, total_cr, places=2)
