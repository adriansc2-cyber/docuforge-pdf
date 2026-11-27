"""End-to-end automated tests for DocuForge PDF Micro-SaaS."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
import tempfile
import unittest
from http.cookies import SimpleCookie
from pathlib import Path
from unittest.mock import patch
from urllib.parse import urlencode

from app.billing_mp import verify_mp_signature
from app.main import create_app
from app.pdf_engine import render_html_pdf, render_template_pdf


async def _call_asgi(
    app,
    method: str,
    path: str,
    headers: dict[str, str] | None = None,
    body: bytes = b"",
    query_string: str = "",
) -> tuple[int, dict[str, str], bytes]:
    raw_headers = [(k.lower().encode("latin1"), v.encode("latin1")) for k, v in (headers or {}).items()]
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method.upper(),
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": query_string.encode("ascii"),
        "headers": raw_headers,
        "client": ("127.0.0.1", 12345),
        "server": ("testserver", 80),
    }
    sent = False
    status_code = 500
    resp_headers: dict[str, str] = {}
    chunks: list[bytes] = []

    async def receive():
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    async def send(message):
        nonlocal status_code, resp_headers
        if message["type"] == "http.response.start":
            status_code = message["status"]
            for k, v in message.get("headers", []):
                resp_headers[k.decode("latin1").lower()] = v.decode("latin1")
        elif message["type"] == "http.response.body":
            chunks.append(message.get("body", b""))

    await app(scope, receive, send)
    return status_code, resp_headers, b"".join(chunks)


def request(app, method: str, path: str, **kwargs):
    return asyncio.run(_call_asgi(app, method, path, **kwargs))


def _assert_valid_pdf_structure(testcase: unittest.TestCase, pdf_bytes: bytes) -> None:
    testcase.assertTrue(pdf_bytes.startswith(b"%PDF-1.4"), "Missing PDF header")
    testcase.assertIn(b"%%EOF", pdf_bytes[-32:], "Missing %%EOF marker")
    m = re.search(rb"startxref\n(\d+)\n%%EOF", pdf_bytes)
    testcase.assertIsNotNone(m, "Missing startxref offset")
    xref_pos = int(m.group(1))
    testcase.assertEqual(pdf_bytes[xref_pos : xref_pos + 4], b"xref", "startxref does not point to xref table")
    # Verify each in-use object offset points to '<id> 0 obj'
    xref_block = pdf_bytes[xref_pos:].decode("ascii", errors="ignore")
    entries = re.findall(r"(\d{10}) 00000 n", xref_block)
    testcase.assertGreaterEqual(len(entries), 5)
    for idx, off_str in enumerate(entries, start=1):
        off = int(off_str)
        expected_prefix = f"{idx} 0 obj".encode("ascii")
        testcase.assertEqual(pdf_bytes[off : off + len(expected_prefix)], expected_prefix)


class TestPdfEngine(unittest.TestCase):
    def test_invoice_receipt_report_valid_pdfs(self) -> None:
        invoice_pdf = render_template_pdf(
            "invoice",
            {
                "invoice_number": "0001-00000099",
                "company": {"name": "Empresa Ñandú S.A.", "tax_id": "30-11111111-1"},
                "customer": {"name": "María José Pérez", "address": "Av. Libertador 100"},
                "items": [
                    {"description": "Servicio técnico especializado (acción rápida)", "quantity": 2, "unit_price": 5000},
                    {"description": "Soporte mensual", "quantity": 1, "unit_price": 12000},
                ],
                "tax_rate": 21,
                "notes": "Válido como comprobante interno.",
            },
        )
        _assert_valid_pdf_structure(self, invoice_pdf)

        receipt_pdf = render_template_pdf(
            "receipt",
            {"receipt_number": "REC-77", "payer_name": "Carlos López", "amount": 9500, "concept": "Plan Starter"},
        )
        _assert_valid_pdf_structure(self, receipt_pdf)

        report_pdf = render_template_pdf(
            "report",
            {
                "title": "Reporte Anual",
                "metrics": [{"label": "Ingresos", "value": "$120.000"}, {"label": "Clientes", "value": "48"}],
                "table": {"headers": ["Mes", "PDFs"], "rows": [["Octubre", "400"], ["Noviembre", "950"]]},
                "sections": [{"heading": "Conclusión", "body": "Crecimiento sostenido sin intervención manual."}],
            },
        )
        _assert_valid_pdf_structure(self, report_pdf)

    def test_html_to_pdf_pagination_and_tables(self) -> None:
        paragraphs = "".join(f"<p>Párrafo número {i} con contenido de prueba para verificar salto de página automático.</p>" for i in range(60))
        html = f"<h1>Título Principal</h1><h2>Subtítulo</h2><ul><li>Elemento A</li><li>Elemento B</li></ul><table><tr><th>Col1</th><th>Col2</th></tr><tr><td>1</td><td>2</td></tr></table>{paragraphs}"
        pdf_bytes, backend = render_html_pdf(html, page_size="A4", backend="pure_python")
        self.assertEqual(backend, "pure_python")
        _assert_valid_pdf_structure(self, pdf_bytes)
        self.assertIn(b"/Count 2", pdf_bytes)


class TestAppEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmp_dir.name) / "test.db")
        self.app = create_app(
            {
                "APP_ENV": "development",
                "BASE_URL": "http://testserver",
                "SECRET_KEY": "test-secret-key",
                "ADMIN_SECRET": "test-admin-secret",
                "DATABASE_PATH": self.db_path,
                "MP_ACCESS_TOKEN": "",
                "MP_WEBHOOK_SECRET": "whsec_test_123",
            }
        )

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def test_registration_api_pdf_and_quota_enforcement(self) -> None:
        # 1. Health check
        st, _, body = request(self.app, "GET", "/health")
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(body)["status"], "ok")

        # 2. Register via portal form -> receives session cookie + raw key
        form_body = urlencode({"email": "dev@example.com", "name": "Dev Studio"}).encode("utf-8")
        st, headers, html = request(
            self.app,
            "POST",
            "/portal/register",
            headers={"content-type": "application/x-www-form-urlencoded"},
            body=form_body,
        )
        self.assertEqual(st, 200)
        match = re.search(rb"df_live_[A-Za-z0-9_-]+", html)
        self.assertIsNotNone(match, "API key not displayed on registration")
        api_key = match.group(0).decode("ascii")

        # Extract session cookie
        cookie = SimpleCookie()
        cookie.load(headers["set-cookie"])
        cookie_hdr = f"df_session={cookie['df_session'].value}"

        # 3. Call /v1/usage
        st, _, usage_body = request(
            self.app, "GET", "/v1/usage", headers={"authorization": f"Bearer {api_key}"}
        )
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(usage_body)["quota"]["limit"], 50)

        # 4. Generate invoice PDF via API
        payload = json.dumps(
            {
                "template": "invoice",
                "data": {
                    "invoice_number": "A-001",
                    "items": [{"description": "Item 1", "quantity": 1, "unit_price": 100}],
                },
            }
        ).encode("utf-8")
        st, pdf_headers, pdf_bytes = request(
            self.app,
            "POST",
            "/v1/pdf/template",
            headers={"authorization": f"Bearer {api_key}", "content-type": "application/json"},
            body=payload,
        )
        self.assertEqual(st, 200)
        self.assertEqual(pdf_headers["content-type"], "application/pdf")
        self.assertEqual(pdf_headers["x-quota-remaining"], "49")
        _assert_valid_pdf_structure(self, pdf_bytes)

        # 5. Generate HTML PDF via API
        html_payload = json.dumps({"html": "<h1>Hola</h1><p>Prueba</p>"}).encode("utf-8")
        st, _, pdf_html_bytes = request(
            self.app,
            "POST",
            "/v1/pdf/html",
            headers={"x-api-key": api_key, "content-type": "application/json"},
            body=html_payload,
        )
        self.assertEqual(st, 200)
        _assert_valid_pdf_structure(self, pdf_html_bytes)

        # 6. Exhaust free quota (48 remaining) and confirm 429 on 51st call
        user = self.app.state.storage.get_user_by_email("dev@example.com")
        for _ in range(48):
            self.app.state.storage.record_usage(user["id"], "/v1/pdf/template", 200)

        st, _, err_body = request(
            self.app,
            "POST",
            "/v1/pdf/template",
            headers={"authorization": f"Bearer {api_key}", "content-type": "application/json"},
            body=payload,
        )
        self.assertEqual(st, 429)
        self.assertIn("upgrade_url", json.loads(err_body))

        # 7. Sandbox activation raises limit to 1500
        st, _, _ = request(
            self.app,
            "POST",
            "/portal/sandbox-activate",
            headers={"cookie": cookie_hdr, "content-type": "application/x-www-form-urlencoded"},
            body=urlencode({"plan_id": "starter"}).encode("utf-8"),
        )
        self.assertEqual(st, 200)
        st, _, usage_after = request(
            self.app, "GET", "/v1/usage", headers={"authorization": f"Bearer {api_key}"}
        )
        self.assertEqual(json.loads(usage_after)["quota"]["limit"], 1500)

    def test_mercadopago_webhook_signature_and_idempotency(self) -> None:
        user, _, raw_key = self.app.state.storage.register_or_get_user("buyer@empresa.com", "Buyer")
        secret = "whsec_test_123"
        data_id = "99887766"
        req_id = "req-abc-123"
        ts = "1704908010"
        manifest = f"id:{data_id};request-id:{req_id};ts:{ts};"
        sig = hmac.new(secret.encode(), manifest.encode(), hashlib.sha256).hexdigest()

        self.assertTrue(verify_mp_signature(secret, f"ts={ts},v1={sig}", req_id, data_id))
        self.assertFalse(verify_mp_signature(secret, f"ts={ts},v1=deadbeef", req_id, data_id))

        # Reject invalid webhook signature
        st, _, _ = request(
            self.app,
            "POST",
            "/webhooks/mercadopago",
            query_string=f"data.id={data_id}&type=payment",
            headers={"x-signature": f"ts={ts},v1=invalid", "x-request-id": req_id, "content-type": "application/json"},
            body=json.dumps({"type": "payment", "data": {"id": data_id}}).encode("utf-8"),
        )
        self.assertEqual(st, 401)

        # Valid signature + mocked MP payment lookup -> upgrades user to pro
        mock_payment = {
            "id": int(data_id),
            "status": "approved",
            "external_reference": f"{user['id']}:pro",
            "payer": {"id": "payer-42"},
        }
        with patch.object(self.app.state.billing, "fetch_payment", return_value=mock_payment):
            st, _, resp_body = request(
                self.app,
                "POST",
                "/webhooks/mercadopago",
                query_string=f"data.id={data_id}&type=payment",
                headers={"x-signature": f"ts={ts},v1={sig}", "x-request-id": req_id, "content-type": "application/json"},
                body=json.dumps({"type": "payment", "action": "payment.created", "data": {"id": data_id}}).encode("utf-8"),
            )
            self.assertEqual(st, 200)
            self.assertEqual(json.loads(resp_body)["status"], "activated")

            # Replay exact same webhook -> idempotent duplicate
            st2, _, resp_body2 = request(
                self.app,
                "POST",
                "/webhooks/mercadopago",
                query_string=f"data.id={data_id}&type=payment",
                headers={"x-signature": f"ts={ts},v1={sig}", "x-request-id": req_id, "content-type": "application/json"},
                body=json.dumps({"type": "payment", "action": "payment.created", "data": {"id": data_id}}).encode("utf-8"),
            )
            self.assertEqual(st2, 200)
            self.assertEqual(json.loads(resp_body2)["status"], "duplicate")

        # Confirm user quota reflects Pro plan (10000)
        st, _, usage = request(self.app, "GET", "/v1/usage", headers={"authorization": f"Bearer {raw_key}"})
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(usage)["quota"]["limit"], 10000)

        # Admin metrics endpoint requires secret
        st_unauth, _, _ = request(self.app, "GET", "/admin/metrics")
        self.assertEqual(st_unauth, 401)
        st_ok, _, metrics_body = request(
            self.app, "GET", "/admin/metrics", headers={"x-admin-key": "test-admin-secret"}
        )
        self.assertEqual(st_ok, 200)
        self.assertEqual(json.loads(metrics_body)["users_by_plan"]["pro"], 1)

    def test_landing_portal_keys_and_playground(self) -> None:
        # Landing renders cleanly
        st, _, landing_html = request(self.app, "GET", "/")
        self.assertEqual(st, 200)
        self.assertIn(b"DocuForge PDF", landing_html)

        # Register and test portal login + key creation + revocation + playground PDF
        st, headers, html = request(
            self.app,
            "POST",
            "/portal/register",
            headers={"content-type": "application/x-www-form-urlencoded"},
            body=urlencode({"email": "portal@example.com", "name": "Portal User"}).encode("utf-8"),
        )
        self.assertEqual(st, 200)
        api_key = re.search(rb"df_live_[A-Za-z0-9_-]+", html).group(0).decode("ascii")

        # Login with email + api_key
        st, login_headers, _ = request(
            self.app,
            "POST",
            "/portal/login",
            headers={"content-type": "application/x-www-form-urlencoded"},
            body=urlencode({"email": "portal@example.com", "api_key": api_key}).encode("utf-8"),
        )
        self.assertEqual(st, 303)
        cookie = SimpleCookie()
        cookie.load(login_headers["set-cookie"])
        cookie_hdr = f"df_session={cookie['df_session'].value}"

        # Portal GET renders
        st, _, portal_html = request(self.app, "GET", "/portal", headers={"cookie": cookie_hdr})
        self.assertEqual(st, 200)
        self.assertIn(b"Playground en vivo", portal_html)

        # Playground generates valid PDF
        st, pg_headers, pg_pdf = request(
            self.app,
            "POST",
            "/portal/playground",
            headers={"cookie": cookie_hdr, "content-type": "application/x-www-form-urlencoded"},
            body=urlencode({"mode": "html", "page_size": "A4", "payload": "<h1>Test</h1><p>Hola</p>"}).encode("utf-8"),
        )
        self.assertEqual(st, 200)
        self.assertEqual(pg_headers["content-type"], "application/pdf")
        _assert_valid_pdf_structure(self, pg_pdf)

        # Revoke initial key then create a fresh key
        user = self.app.state.storage.get_user_by_email("portal@example.com")
        keys = self.app.state.storage.list_api_keys(user["id"])
        st, _, _ = request(
            self.app,
            "POST",
            f"/portal/keys/{keys[0]['id']}/revoke",
            headers={"cookie": cookie_hdr},
        )
        self.assertEqual(st, 200)

        st, _, key_html = request(
            self.app,
            "POST",
            "/portal/keys",
            headers={"cookie": cookie_hdr, "content-type": "application/x-www-form-urlencoded"},
            body=urlencode({"name": "Segunda Key"}).encode("utf-8"),
        )
        self.assertEqual(st, 200)
        self.assertIn(b"df_live_", key_html)

    def test_openapi_seo_free_tools_and_rapidapi_proxy(self) -> None:
        # OpenAPI spec and SEO files
        st, _, spec_raw = request(self.app, "GET", "/openapi.json")
        self.assertEqual(st, 200)
        spec = json.loads(spec_raw)
        self.assertIn("/v1/pdf/template", spec["paths"])

        st, _, sitemap = request(self.app, "GET", "/sitemap.xml")
        self.assertEqual(st, 200)
        self.assertIn(b"/gratis/factura", sitemap)

        # Free no-login tools + rate limit
        st, _, free_page = request(self.app, "GET", "/gratis/factura")
        self.assertEqual(st, 200)
        self.assertIn(b"Descargar PDF Gratis Ahora", free_page)

        for _ in range(10):
            st, hdrs, pdf_bytes = request(
                self.app,
                "POST",
                "/gratis/render",
                headers={"content-type": "application/x-www-form-urlencoded"},
                body=urlencode({"tool_mode": "invoice", "company_name": "Acme", "customer_name": "Juan"}).encode("utf-8"),
            )
            self.assertEqual(st, 200)
            self.assertEqual(hdrs["content-type"], "application/pdf")
            _assert_valid_pdf_structure(self, pdf_bytes)

        # 11th call from same IP hits daily limit 429
        st_limit, _, _ = request(
            self.app,
            "POST",
            "/gratis/render",
            headers={"content-type": "application/x-www-form-urlencoded"},
            body=urlencode({"tool_mode": "html", "html_content": "<p>Hola</p>"}).encode("utf-8"),
        )
        self.assertEqual(st_limit, 429)

        # RapidAPI proxy secret auth
        rapid_app = create_app(
            {
                "APP_ENV": "development",
                "BASE_URL": "http://testserver",
                "SECRET_KEY": "test-secret",
                "ADMIN_SECRET": "test-admin",
                "DATABASE_PATH": str(Path(self.tmp_dir.name) / "rapid.db"),
                "RAPIDAPI_PROXY_SECRET": "rapid-secret-xyz",
            }
        )
        st_bad, _, _ = request(
            rapid_app,
            "POST",
            "/v1/pdf/html",
            headers={"x-rapidapi-proxy-secret": "wrong", "content-type": "application/json"},
            body=json.dumps({"html": "<p>Hi</p>"}).encode("utf-8"),
        )
        self.assertEqual(st_bad, 401)

        st_ok, _, rapid_pdf = request(
            rapid_app,
            "POST",
            "/v1/pdf/html",
            headers={
                "x-rapidapi-proxy-secret": "rapid-secret-xyz",
                "x-rapidapi-user": "global_buyer_1",
                "content-type": "application/json",
            },
            body=json.dumps({"html": "<h1>RapidAPI</h1>"}).encode("utf-8"),
        )
        self.assertEqual(st_ok, 200)
        _assert_valid_pdf_structure(self, rapid_pdf)


if __name__ == "__main__":
    unittest.main()
