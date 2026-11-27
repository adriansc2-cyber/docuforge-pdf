"""Starlette ASGI application for DocuForge PDF Micro-SaaS."""

from __future__ import annotations

from datetime import datetime, timezone
import hmac
import json
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from jinja2 import Environment, FileSystemLoader, select_autoescape
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

from app.billing_mp import BillingError, MercadoPagoBilling
from app.config import PLANS, get_plan_price, load_settings
from app.pdf_engine import render_html_pdf, render_template_pdf
from app.storage import Storage


TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
SESSION_COOKIE = "df_session"
SESSION_MAX_AGE = 60 * 60 * 24 * 14  # 14 days

SAMPLE_INVOICE_JSON = json.dumps(
    {
        "invoice_number": "0001-00000142",
        "date": "2026-11-26",
        "due_date": "2026-12-10",
        "currency": "ARS",
        "tax_rate": 21,
        "accent_color": "#2563eb",
        "company": {
            "name": "DocuForge Studio S.R.L.",
            "tax_id": "30-71234567-9",
            "address": "Av. Corrientes 1234, CABA",
            "email": "facturacion@docuforge.app",
        },
        "customer": {
            "name": "Comercio Ejemplo S.A.",
            "tax_id": "30-69876543-2",
            "address": "San Martín 450, Córdoba",
            "email": "pagos@ejemplo.com",
        },
        "items": [
            {"description": "Implementación API de Facturación", "quantity": 1, "unit_price": 45000},
            {"description": "Pack mensual 1.500 documentos PDF", "quantity": 1, "unit_price": 15000},
        ],
        "notes": "Gracias por operar con nosotros. Pago acreditado automáticamente.",
    },
    indent=2,
    ensure_ascii=False,
)

SAMPLE_RECEIPT_JSON = json.dumps(
    {
        "receipt_number": "REC-2026-0089",
        "date": "2026-11-26",
        "issuer_name": "Academia Digital",
        "payer_name": "Lucía Fernández",
        "payer_email": "lucia@correo.com",
        "amount": 18500,
        "currency": "ARS",
        "payment_method": "Mercado Pago",
        "reference": "MP-98374122",
        "concept": "Suscripción mensual Plan Pro",
        "notes": "Comprobante válido generado automáticamente.",
    },
    indent=2,
    ensure_ascii=False,
)

SAMPLE_REPORT_JSON = json.dumps(
    {
        "title": "Reporte Operativo Mensual",
        "subtitle": "Automatización Documental",
        "author": "Sistema DocuForge",
        "date": "2026-11-26",
        "summary": "Resumen de métricas generadas automáticamente sin intervención manual.",
        "metrics": [
            {"label": "PDFs generados", "value": "1.420"},
            {"label": "Tiempo medio", "value": "18 ms"},
            {"label": "Disponibilidad", "value": "99.98%"},
        ],
        "table": {
            "headers": ["Endpoint", "Llamadas", "Éxito"],
            "rows": [
                ["/v1/pdf/template (invoice)", "910", "100%"],
                ["/v1/pdf/template (receipt)", "320", "100%"],
                ["/v1/pdf/html", "190", "99.5%"],
            ],
        },
    },
    indent=2,
    ensure_ascii=False,
)


def create_app(custom_settings: dict[str, str] | None = None) -> Starlette:
    """Create configured Starlette app instance."""
    settings = load_settings()
    if custom_settings:
        settings.update(custom_settings)

    storage = Storage(settings["DATABASE_PATH"])
    billing = MercadoPagoBilling(settings, storage)
    serializer = URLSafeTimedSerializer(settings["SECRET_KEY"], salt="docuforge-session")
    jinja_env = Environment(
        loader=FileSystemLoader(str(TEMPLATES_DIR)),
        autoescape=select_autoescape(["html", "xml"]),
    )

    def _render_html(name: str, context: dict[str, Any], status_code: int = 200) -> HTMLResponse:
        tpl = jinja_env.get_template(name)
        return HTMLResponse(tpl.render(**context), status_code=status_code)

    def _get_session_user(request: Request) -> dict[str, Any] | None:
        token = request.cookies.get(SESSION_COOKIE)
        if not token:
            return None
        try:
            data = serializer.loads(token, max_age=SESSION_MAX_AGE)
            user_id = data.get("uid")
            if not user_id:
                return None
            return storage.get_user_by_id(user_id)
        except (BadSignature, SignatureExpired):
            return None

    def _set_session_cookie(response: Response, user_id: str) -> None:
        token = serializer.dumps({"uid": user_id})
        response.set_cookie(
            SESSION_COOKIE,
            token,
            max_age=SESSION_MAX_AGE,
            httponly=True,
            samesite="lax",
            secure=settings["BASE_URL"].startswith("https://"),
        )

    def _extract_api_key(request: Request) -> str:
        auth = request.headers.get("authorization", "")
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        return request.headers.get("x-api-key", "").strip()

    def _plan_cards() -> list[dict[str, Any]]:
        cards = []
        for pid in ("free", "starter", "pro"):
            p = PLANS[pid]
            price, currency = get_plan_price(pid, settings)
            cards.append(
                {
                    "id": p.id,
                    "name": p.name,
                    "monthly_quota": p.monthly_quota,
                    "price": price,
                    "currency": currency,
                    "description": p.description,
                    "features": p.features,
                }
            )
        return cards

    def _portal_context(
        request: Request,
        user: dict[str, Any] | None,
        flash_ok: str | None = None,
        flash_err: str | None = None,
        new_raw_key: str | None = None,
    ) -> dict[str, Any]:
        billing_param = request.query_params.get("billing")
        if not flash_ok and billing_param == "success":
            flash_ok = "Pago registrado. Tu plan se actualizará automáticamente al confirmarse el webhook."
        elif not flash_err and billing_param == "failure":
            flash_err = "El pago fue cancelado o rechazado."

        paid_plans = [c for c in _plan_cards() if c["id"] != "free"]
        return {
            "app_name": settings["APP_NAME"],
            "app_env": settings["APP_ENV"],
            "mp_configured": billing.is_configured,
            "user": user,
            "quota": storage.check_quota(user["id"]) if user else None,
            "keys": storage.list_api_keys(user["id"]) if user else [],
            "paid_plans": paid_plans,
            "flash_ok": flash_ok,
            "flash_err": flash_err,
            "new_raw_key": new_raw_key,
            "sample_invoice_json": SAMPLE_INVOICE_JSON,
            "sample_receipt_json": SAMPLE_RECEIPT_JSON,
            "sample_report_json": SAMPLE_REPORT_JSON,
        }

    # --- Public & Portal Routes ---

    async def landing(request: Request) -> Response:
        return _render_html(
            "landing.html",
            {
                "app_name": settings["APP_NAME"],
                "base_url": settings["BASE_URL"],
                "plans": _plan_cards(),
                "error": request.query_params.get("error"),
            },
        )

    async def portal(request: Request) -> Response:
        user = _get_session_user(request)
        return _render_html("portal.html", _portal_context(request, user))

    async def portal_register(request: Request) -> Response:
        form = await request.form()
        email = str(form.get("email") or "").strip()
        name = str(form.get("name") or "").strip()
        try:
            user, created, raw_key = storage.register_or_get_user(email=email, name=name)
        except ValueError as exc:
            return RedirectResponse(f"/?{urlencode({'error': str(exc)})}", status_code=303)

        if not created:
            return _render_html(
                "portal.html",
                _portal_context(
                    request,
                    None,
                    flash_err="Ese email ya está registrado. Ingresa con tu email y tu API Key existente.",
                ),
                status_code=400,
            )

        resp = _render_html(
            "portal.html",
            _portal_context(
                request,
                user,
                flash_ok="Cuenta creada con éxito. Tu plan Free (50 PDFs/mes) ya está activo.",
                new_raw_key=raw_key,
            ),
        )
        _set_session_cookie(resp, user["id"])
        return resp

    async def portal_login(request: Request) -> Response:
        form = await request.form()
        email = str(form.get("email") or "").strip().lower()
        raw_key = str(form.get("api_key") or "").strip()
        auth = storage.authenticate_api_key(raw_key)
        if not auth or auth[0]["email"].lower() != email:
            return _render_html(
                "portal.html",
                _portal_context(request, None, flash_err="Email o API Key inválidos."),
                status_code=401,
            )
        user = auth[0]
        resp = RedirectResponse("/portal", status_code=303)
        _set_session_cookie(resp, user["id"])
        return resp

    async def portal_logout(request: Request) -> Response:
        resp = RedirectResponse("/portal", status_code=303)
        resp.delete_cookie(SESSION_COOKIE)
        return resp

    async def portal_create_key(request: Request) -> Response:
        user = _get_session_user(request)
        if not user:
            return RedirectResponse("/portal", status_code=303)
        form = await request.form()
        key_name = str(form.get("name") or "API Key").strip()
        try:
            _, raw_key = storage.create_api_key(user["id"], name=key_name)
            return _render_html(
                "portal.html",
                _portal_context(request, user, flash_ok="API Key generada.", new_raw_key=raw_key),
            )
        except ValueError as exc:
            return _render_html(
                "portal.html",
                _portal_context(request, user, flash_err=str(exc)),
                status_code=400,
            )

    async def portal_revoke_key(request: Request) -> Response:
        user = _get_session_user(request)
        if not user:
            return RedirectResponse("/portal", status_code=303)
        key_id = request.path_params["key_id"]
        revoked = storage.revoke_api_key(user["id"], key_id)
        msg_ok = "API Key revocada." if revoked else None
        msg_err = None if revoked else "No se encontró la API Key."
        return _render_html("portal.html", _portal_context(request, user, flash_ok=msg_ok, flash_err=msg_err))

    async def portal_checkout(request: Request) -> Response:
        user = _get_session_user(request)
        if not user:
            return RedirectResponse("/portal", status_code=303)
        form = await request.form()
        plan_id = str(form.get("plan_id") or "")
        mode = str(form.get("mode") or "preference")
        try:
            checkout = billing.create_checkout(user, plan_id=plan_id, mode=mode)
            if checkout.get("mode") == "sandbox_unconfigured":
                return _render_html(
                    "portal.html",
                    _portal_context(request, user, flash_err=checkout.get("message")),
                )
            return RedirectResponse(checkout["checkout_url"], status_code=303)
        except BillingError as exc:
            return _render_html("portal.html", _portal_context(request, user, flash_err=str(exc)), status_code=400)

    async def portal_sandbox_activate(request: Request) -> Response:
        user = _get_session_user(request)
        if not user:
            return RedirectResponse("/portal", status_code=303)
        form = await request.form()
        plan_id = str(form.get("plan_id") or "starter")
        try:
            billing.simulate_sandbox_activation(user["id"], plan_id)
            refreshed = storage.get_user_by_id(user["id"])
            return _render_html(
                "portal.html",
                _portal_context(request, refreshed, flash_ok=f"Plan '{plan_id}' activado en modo sandbox."),
            )
        except (PermissionError, BillingError) as exc:
            return _render_html("portal.html", _portal_context(request, user, flash_err=str(exc)), status_code=403)

    async def portal_playground(request: Request) -> Response:
        user = _get_session_user(request)
        if not user:
            return RedirectResponse("/portal", status_code=303)
        quota = storage.check_quota(user["id"])
        if not quota["allowed"]:
            return _render_html(
                "portal.html",
                _portal_context(request, user, flash_err="Cuota mensual alcanzada. Actualiza tu plan para generar más PDFs."),
                status_code=429,
            )
        form = await request.form()
        mode = str(form.get("mode") or "invoice")
        page_size = str(form.get("page_size") or "A4")
        payload_raw = str(form.get("payload") or "")
        t0 = time.perf_counter()
        try:
            if mode == "html":
                pdf_bytes, _ = render_html_pdf(payload_raw, page_size=page_size, backend=settings["PDF_BACKEND"])
                endpoint = "/portal/playground/html"
                tpl_name = "html"
            else:
                data = json.loads(payload_raw)
                pdf_bytes = render_template_pdf(mode, data, page_size=page_size)
                endpoint = "/portal/playground/template"
                tpl_name = mode
        except (ValueError, json.JSONDecodeError) as exc:
            return _render_html("portal.html", _portal_context(request, user, flash_err=f"Payload inválido: {exc}"), status_code=400)

        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        storage.record_usage(
            user_id=user["id"],
            endpoint=endpoint,
            status_code=200,
            bytes_generated=len(pdf_bytes),
            duration_ms=elapsed_ms,
            template=tpl_name,
        )
        return Response(
            content=pdf_bytes,
            media_type="application/pdf",
            headers={"Content-Disposition": f'inline; filename="docuforge-{tpl_name}.pdf"'},
        )

    # --- Public JSON API v1 ---

    def _auth_and_quota(request: Request) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]] | JSONResponse:
        # Channel 1: RapidAPI Marketplace proxy authentication (billing handled by RapidAPI in USD)
        rapid_secret = settings.get("RAPIDAPI_PROXY_SECRET", "").strip()
        provided_rapid = request.headers.get("x-rapidapi-proxy-secret", "").strip()
        if rapid_secret and provided_rapid and hmac.compare_digest(provided_rapid, rapid_secret):
            rapid_user = request.headers.get("x-rapidapi-user", "rapidapi-anonymous").strip() or "rapidapi-anonymous"
            email = f"{rapid_user}@rapidapi.proxy"
            user, _, _ = storage.register_or_get_user(email=email, name=f"RapidAPI:{rapid_user}")
            return (
                user,
                {"id": None, "name": "rapidapi-proxy"},
                {"allowed": True, "used": 0, "limit": 100000, "remaining": 100000, "plan_id": "rapidapi", "plan_name": "RapidAPI"},
            )

        # Channel 2: Direct API Key authentication (Mercado Pago / Free tier)
        raw_key = _extract_api_key(request)
        auth = storage.authenticate_api_key(raw_key)
        if not auth:
            return JSONResponse({"error": "API Key inválida o ausente."}, status_code=401)
        user, key_info = auth
        quota = storage.check_quota(user["id"])
        if not quota["allowed"]:
            return JSONResponse(
                {
                    "error": "Cuota mensual de PDFs excedida.",
                    "plan": quota["plan_id"],
                    "used": quota["used"],
                    "limit": quota["limit"],
                    "upgrade_url": f"{settings['BASE_URL']}/portal",
                },
                status_code=429,
            )
        return user, key_info, quota

    async def api_render_template(request: Request) -> Response:
        gate = _auth_and_quota(request)
        if isinstance(gate, JSONResponse):
            return gate
        user, key_info, quota = gate

        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "Body JSON inválido."}, status_code=400)

        template_name = str(body.get("template") or "invoice")
        data = body.get("data")
        if not isinstance(data, dict):
            return JSONResponse({"error": "El campo 'data' debe ser un objeto JSON."}, status_code=400)
        page_size = str(body.get("page_size") or "A4")
        filename = str(body.get("filename") or f"{template_name}.pdf").replace('"', "")

        t0 = time.perf_counter()
        try:
            pdf_bytes = render_template_pdf(template_name, data, page_size=page_size)
        except ValueError as exc:
            storage.record_usage(user["id"], "/v1/pdf/template", 400, api_key_id=key_info["id"], template=template_name)
            return JSONResponse({"error": str(exc)}, status_code=400)

        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        storage.record_usage(
            user_id=user["id"],
            api_key_id=key_info["id"],
            endpoint="/v1/pdf/template",
            template=template_name,
            bytes_generated=len(pdf_bytes),
            duration_ms=elapsed_ms,
            status_code=200,
        )
        return Response(
            content=pdf_bytes,
            media_type="application/pdf",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "X-Quota-Limit": str(quota["limit"]),
                "X-Quota-Remaining": str(max(0, quota["remaining"] - 1)),
                "X-Render-Time-Ms": str(elapsed_ms),
            },
        )

    async def api_render_html(request: Request) -> Response:
        gate = _auth_and_quota(request)
        if isinstance(gate, JSONResponse):
            return gate
        user, key_info, quota = gate

        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "Body JSON inválido."}, status_code=400)

        html_content = str(body.get("html") or "")
        page_size = str(body.get("page_size") or "A4")
        filename = str(body.get("filename") or "document.pdf").replace('"', "")

        t0 = time.perf_counter()
        try:
            pdf_bytes, backend_used = render_html_pdf(html_content, page_size=page_size, backend=settings["PDF_BACKEND"])
        except (ValueError, RuntimeError) as exc:
            storage.record_usage(user["id"], "/v1/pdf/html", 400, api_key_id=key_info["id"], template="html")
            return JSONResponse({"error": str(exc)}, status_code=400)

        elapsed_ms = int((time.perf_counter() - t0) * 1000)
        storage.record_usage(
            user_id=user["id"],
            api_key_id=key_info["id"],
            endpoint="/v1/pdf/html",
            template=f"html:{backend_used}",
            bytes_generated=len(pdf_bytes),
            duration_ms=elapsed_ms,
            status_code=200,
        )
        return Response(
            content=pdf_bytes,
            media_type="application/pdf",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}"',
                "X-Quota-Limit": str(quota["limit"]),
                "X-Quota-Remaining": str(max(0, quota["remaining"] - 1)),
                "X-Render-Backend": backend_used,
                "X-Render-Time-Ms": str(elapsed_ms),
            },
        )

    async def api_usage(request: Request) -> Response:
        raw_key = _extract_api_key(request)
        auth = storage.authenticate_api_key(raw_key)
        if not auth:
            return JSONResponse({"error": "API Key inválida o ausente."}, status_code=401)
        user, _ = auth
        return JSONResponse({"user": {"email": user["email"], "plan_id": user["plan_id"]}, "quota": storage.check_quota(user["id"])})

    async def api_checkout(request: Request) -> Response:
        raw_key = _extract_api_key(request)
        auth = storage.authenticate_api_key(raw_key)
        if not auth:
            return JSONResponse({"error": "API Key inválida o ausente."}, status_code=401)
        user, _ = auth
        try:
            body = await request.json()
        except Exception:
            body = {}
        plan_id = str(body.get("plan_id") or "starter")
        mode = str(body.get("mode") or "preference")
        try:
            result = billing.create_checkout(user, plan_id=plan_id, mode=mode)
            return JSONResponse(result)
        except BillingError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)

    # --- Webhooks & Operations ---

    async def mercadopago_webhook(request: Request) -> Response:
        try:
            payload = await request.json()
        except Exception:
            payload = {}
        query_params = dict(request.query_params)
        headers = {k.lower(): v for k, v in request.headers.items()}
        try:
            result = billing.process_webhook(payload=payload, query_params=query_params, headers=headers)
            return JSONResponse(result, status_code=200)
        except PermissionError as exc:
            return JSONResponse({"error": str(exc)}, status_code=401)
        except BillingError as exc:
            return JSONResponse({"error": str(exc)}, status_code=502)

    async def health(request: Request) -> Response:
        metrics = storage.get_admin_metrics()
        return JSONResponse(
            {
                "status": "ok",
                "app": settings["APP_NAME"],
                "db": "ok",
                "total_users": metrics["total_users"],
                "mp_configured": billing.is_configured,
            }
        )

    async def admin_metrics(request: Request) -> Response:
        provided = request.headers.get("x-admin-key", "")
        expected = settings["ADMIN_SECRET"]
        if not expected or not hmac.compare_digest(provided, expected):
            return JSONResponse({"error": "No autorizado."}, status_code=401)
        return JSONResponse(storage.get_admin_metrics())

    # --- SEO Free Lead-Magnet Tools & OpenAPI ---

    async def free_invoice_tool(request: Request) -> Response:
        return _render_html(
            "free_tools.html",
            {
                "app_name": settings["APP_NAME"],
                "tool_mode": "invoice",
                "page_title": "Generador de Facturas PDF Gratis Online",
                "meta_description": "Crea y descarga facturas o comprobantes en PDF al instante sin registrarte.",
            },
        )

    async def free_html_tool(request: Request) -> Response:
        return _render_html(
            "free_tools.html",
            {
                "app_name": settings["APP_NAME"],
                "tool_mode": "html",
                "page_title": "Convertidor HTML a PDF Gratis Online",
                "meta_description": "Convierte código HTML y tablas en un documento PDF limpio en segundos.",
            },
        )

    async def free_tool_render(request: Request) -> Response:
        client_ip = request.headers.get("x-forwarded-for", "").split(",")[0].strip() or (request.client.host if request.client else "unknown")
        daily_limit = int(settings.get("FREE_TOOL_DAILY_LIMIT", "10"))
        if not storage.consume_public_tool_quota(client_ip, daily_limit):
            return HTMLResponse(
                "<h2>Límite diario gratuito alcanzado</h2><p>Crea tu cuenta gratis en el <a href='/portal'>Portal</a> para obtener 50 PDFs/mes vía API.</p>",
                status_code=429,
            )
        form = await request.form()
        tool_mode = str(form.get("tool_mode") or "invoice")
        if tool_mode == "html":
            html_content = str(form.get("html_content") or "")
            try:
                pdf_bytes, _ = render_html_pdf(html_content, page_size="A4", backend=settings["PDF_BACKEND"])
            except ValueError as exc:
                return HTMLResponse(f"<p>Error: {exc}</p>", status_code=400)
            fname = "documento-gratis.pdf"
        else:
            qty = float(form.get("item_qty") or 1)
            price = float(form.get("item_price") or 0)
            tax_rate = float(form.get("tax_rate") or 0)
            data = {
                "invoice_number": str(form.get("invoice_number") or "0001-00000001"),
                "date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                "currency": str(form.get("currency") or "ARS"),
                "tax_rate": tax_rate,
                "company": {
                    "name": str(form.get("company_name") or "Emisor"),
                    "tax_id": str(form.get("company_tax_id") or ""),
                },
                "customer": {"name": str(form.get("customer_name") or "Cliente Final")},
                "items": [{"description": str(form.get("item_desc") or "Servicio"), "quantity": qty, "unit_price": price}],
                "notes": f"{form.get('notes') or ''} · Automatiza tus PDFs en {settings['BASE_URL']}".strip(),
            }
            pdf_bytes = render_template_pdf("invoice", data, page_size="A4")
            fname = "factura-gratis.pdf"

        return Response(
            content=pdf_bytes,
            media_type="application/pdf",
            headers={"Content-Disposition": f'inline; filename="{fname}"'},
        )

    async def openapi_spec(request: Request) -> Response:
        spec = {
            "openapi": "3.0.3",
            "info": {
                "title": f"{settings['APP_NAME']} API",
                "version": "1.0.0",
                "description": "REST API to generate invoices, receipts, executive reports and HTML documents as PDFs.",
            },
            "servers": [{"url": settings["BASE_URL"]}],
            "components": {
                "securitySchemes": {
                    "BearerAuth": {"type": "http", "scheme": "bearer"},
                    "ApiKeyHeader": {"type": "apiKey", "in": "header", "name": "X-API-Key"},
                }
            },
            "security": [{"BearerAuth": []}, {"ApiKeyHeader": []}],
            "paths": {
                "/v1/pdf/template": {
                    "post": {
                        "summary": "Generate PDF from JSON template",
                        "requestBody": {
                            "required": True,
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "required": ["template", "data"],
                                        "properties": {
                                            "template": {"type": "string", "enum": ["invoice", "receipt", "report"]},
                                            "page_size": {"type": "string", "enum": ["A4", "LETTER"], "default": "A4"},
                                            "filename": {"type": "string", "default": "document.pdf"},
                                            "data": {"type": "object"},
                                        },
                                    }
                                }
                            },
                        },
                        "responses": {
                            "200": {"description": "Generated PDF binary", "content": {"application/pdf": {}}},
                            "401": {"description": "Invalid or missing API key"},
                            "429": {"description": "Monthly quota exceeded"},
                        },
                    }
                },
                "/v1/pdf/html": {
                    "post": {
                        "summary": "Convert HTML string to PDF",
                        "requestBody": {
                            "required": True,
                            "content": {
                                "application/json": {
                                    "schema": {
                                        "type": "object",
                                        "required": ["html"],
                                        "properties": {
                                            "html": {"type": "string"},
                                            "page_size": {"type": "string", "enum": ["A4", "LETTER"], "default": "A4"},
                                            "filename": {"type": "string", "default": "document.pdf"},
                                        },
                                    }
                                }
                            },
                        },
                        "responses": {
                            "200": {"description": "Generated PDF binary", "content": {"application/pdf": {}}},
                        },
                    }
                },
                "/v1/usage": {
                    "get": {
                        "summary": "Check current plan and monthly PDF quota",
                        "responses": {"200": {"description": "Quota JSON"}},
                    }
                },
            },
        }
        return JSONResponse(spec)

    async def robots_txt(request: Request) -> Response:
        body = f"User-agent: *\nAllow: /\nSitemap: {settings['BASE_URL']}/sitemap.xml\n"
        return Response(content=body, media_type="text/plain")

    async def sitemap_xml(request: Request) -> Response:
        base = settings["BASE_URL"]
        urls = ["/", "/portal", "/gratis/factura", "/gratis/html-a-pdf"]
        items = "".join(f"<url><loc>{base}{u}</loc></url>" for u in urls)
        xml = f'<?xml version="1.0" encoding="UTF-8"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{items}</urlset>'
        return Response(content=xml, media_type="application/xml")

    routes = [
        Route("/", landing, methods=["GET"]),
        Route("/portal", portal, methods=["GET"]),
        Route("/portal/register", portal_register, methods=["POST"]),
        Route("/portal/login", portal_login, methods=["POST"]),
        Route("/portal/logout", portal_logout, methods=["POST"]),
        Route("/portal/keys", portal_create_key, methods=["POST"]),
        Route("/portal/keys/{key_id}/revoke", portal_revoke_key, methods=["POST"]),
        Route("/portal/checkout", portal_checkout, methods=["POST"]),
        Route("/portal/sandbox-activate", portal_sandbox_activate, methods=["POST"]),
        Route("/portal/playground", portal_playground, methods=["POST"]),
        Route("/gratis/factura", free_invoice_tool, methods=["GET"]),
        Route("/gratis/html-a-pdf", free_html_tool, methods=["GET"]),
        Route("/gratis/render", free_tool_render, methods=["POST"]),
        Route("/openapi.json", openapi_spec, methods=["GET"]),
        Route("/robots.txt", robots_txt, methods=["GET"]),
        Route("/sitemap.xml", sitemap_xml, methods=["GET"]),
        Route("/v1/pdf/template", api_render_template, methods=["POST"]),
        Route("/v1/pdf/html", api_render_html, methods=["POST"]),
        Route("/v1/usage", api_usage, methods=["GET"]),
        Route("/v1/billing/checkout", api_checkout, methods=["POST"]),
        Route("/webhooks/mercadopago", mercadopago_webhook, methods=["POST"]),
        Route("/health", health, methods=["GET"]),
        Route("/admin/metrics", admin_metrics, methods=["GET"]),
    ]

    app = Starlette(debug=settings["APP_ENV"] == "development", routes=routes)
    app.state.settings = settings
    app.state.storage = storage
    app.state.billing = billing
    return app


app = create_app()
