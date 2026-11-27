"""Mercado Pago billing integration: subscriptions (/preapproval), preferences & verified webhooks."""

from __future__ import annotations

import hashlib
import hmac
from typing import Any

import requests

from app.config import get_plan, get_plan_price
from app.storage import Storage


MP_API_BASE = "https://api.mercadopago.com"


class BillingError(RuntimeError):
    """Raised when Mercado Pago checkout or webhook validation fails."""


def parse_external_reference(ref: str | None) -> tuple[str | None, str | None]:
    """Parse 'user_id:plan_id' external_reference safely."""
    if not ref or ":" not in ref:
        return None, None
    user_id, plan_id = ref.split(":", 1)
    user_id = user_id.strip()
    plan_id = plan_id.strip()
    if plan_id not in ("starter", "pro"):
        return None, None
    return user_id or None, plan_id


def verify_mp_signature(
    secret: str,
    x_signature: str | None,
    x_request_id: str | None,
    data_id: str | None,
) -> bool:
    """Verify Mercado Pago v1 webhook HMAC-SHA256 signature."""
    if not secret:
        return True
    if not x_signature:
        return False

    parts: dict[str, str] = {}
    for item in x_signature.split(","):
        if "=" in item:
            k, v = item.split("=", 1)
            parts[k.strip()] = v.strip()

    ts = parts.get("ts")
    v1 = parts.get("v1")
    if not ts or not v1:
        return False

    manifest_segments: list[str] = []
    if data_id:
        manifest_segments.append(f"id:{data_id.lower()};")
    if x_request_id:
        manifest_segments.append(f"request-id:{x_request_id};")
    manifest_segments.append(f"ts:{ts};")
    manifest = "".join(manifest_segments)

    expected = hmac.new(secret.encode("utf-8"), manifest.encode("utf-8"), hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, v1)


class MercadoPagoBilling:
    """Autonomous billing client for Mercado Pago."""

    def __init__(self, settings: dict[str, str], storage: Storage) -> None:
        self.settings = settings
        self.storage = storage

    @property
    def is_configured(self) -> bool:
        return bool(self.settings.get("MP_ACCESS_TOKEN", "").strip())

    def _headers(self) -> dict[str, str]:
        token = self.settings.get("MP_ACCESS_TOKEN", "").strip()
        if not token:
            raise BillingError("MP_ACCESS_TOKEN no configurado.")
        return {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }

    def create_checkout(self, user: dict[str, Any], plan_id: str, mode: str = "preference") -> dict[str, Any]:
        """Create a Mercado Pago checkout URL (subscription preapproval or 30-day preference)."""
        if plan_id not in ("starter", "pro"):
            raise BillingError("Plan inválido para cobro. Usa 'starter' o 'pro'.")

        plan = get_plan(plan_id)
        price, currency = get_plan_price(plan_id, self.settings)
        base_url = self.settings["BASE_URL"]
        ext_ref = f"{user['id']}:{plan.id}"

        if not self.is_configured:
            return {
                "mode": "sandbox_unconfigured",
                "checkout_url": f"{base_url}/portal?billing=sandbox&plan={plan.id}",
                "plan_id": plan.id,
                "amount": price,
                "currency": currency,
                "message": "MP_ACCESS_TOKEN no configurado aún. En modo desarrollo puedes simular el pago desde el portal.",
            }

        if mode == "subscription":
            payload = {
                "reason": f"DocuForge PDF - Plan {plan.name} ({plan.monthly_quota} PDFs/mes)",
                "external_reference": ext_ref,
                "payer_email": user["email"],
                "auto_recurring": {
                    "frequency": 1,
                    "frequency_type": "months",
                    "transaction_amount": price,
                    "currency_id": currency,
                },
                "back_url": f"{base_url}/portal?billing=return",
                "status": "pending",
            }
            resp = requests.post(f"{MP_API_BASE}/preapproval", json=payload, headers=self._headers(), timeout=15)
            if resp.status_code >= 400:
                raise BillingError(f"Error Mercado Pago (/preapproval {resp.status_code}): {resp.text}")
            data = resp.json()
            return {
                "mode": "subscription",
                "id": data.get("id"),
                "checkout_url": data.get("init_point") or data.get("sandbox_init_point"),
                "plan_id": plan.id,
                "amount": price,
                "currency": currency,
            }

        # Default: Checkout Pro Preference (30-day pass / flexible across MP accounts)
        payload = {
            "items": [
                {
                    "id": f"docuforge-{plan.id}",
                    "title": f"DocuForge PDF - Plan {plan.name} (30 días, {plan.monthly_quota} PDFs)",
                    "quantity": 1,
                    "currency_id": currency,
                    "unit_price": price,
                }
            ],
            "payer": {"email": user["email"]},
            "external_reference": ext_ref,
            "back_urls": {
                "success": f"{base_url}/portal?billing=success",
                "failure": f"{base_url}/portal?billing=failure",
                "pending": f"{base_url}/portal?billing=pending",
            },
            "auto_return": "approved",
            "notification_url": f"{base_url}/webhooks/mercadopago",
        }
        resp = requests.post(f"{MP_API_BASE}/checkout/preferences", json=payload, headers=self._headers(), timeout=15)
        if resp.status_code >= 400:
            raise BillingError(f"Error Mercado Pago (/checkout/preferences {resp.status_code}): {resp.text}")
        data = resp.json()
        return {
            "mode": "preference",
            "id": data.get("id"),
            "checkout_url": data.get("init_point") or data.get("sandbox_init_point"),
            "plan_id": plan.id,
            "amount": price,
            "currency": currency,
        }

    def fetch_payment(self, payment_id: str) -> dict[str, Any]:
        resp = requests.get(f"{MP_API_BASE}/v1/payments/{payment_id}", headers=self._headers(), timeout=15)
        if resp.status_code >= 400:
            raise BillingError(f"No se pudo consultar pago {payment_id}: {resp.status_code}")
        return resp.json()

    def fetch_preapproval(self, preapproval_id: str) -> dict[str, Any]:
        resp = requests.get(f"{MP_API_BASE}/preapproval/{preapproval_id}", headers=self._headers(), timeout=15)
        if resp.status_code >= 400:
            raise BillingError(f"No se pudo consultar suscripción {preapproval_id}: {resp.status_code}")
        return resp.json()

    def process_webhook(
        self,
        payload: dict[str, Any],
        query_params: dict[str, str],
        headers: dict[str, str],
    ) -> dict[str, Any]:
        """Validate signature, fetch authoritative MP resource, and apply plan update idempotently."""
        data_id = str((payload.get("data") or {}).get("id") or query_params.get("data.id") or query_params.get("id") or "")
        event_type = str(payload.get("type") or query_params.get("type") or query_params.get("topic") or "")
        action = str(payload.get("action") or "")

        secret = self.settings.get("MP_WEBHOOK_SECRET", "").strip()
        if secret:
            ok = verify_mp_signature(
                secret=secret,
                x_signature=headers.get("x-signature"),
                x_request_id=headers.get("x-request-id"),
                data_id=data_id,
            )
            if not ok:
                raise PermissionError("Firma de webhook Mercado Pago inválida.")

        if not data_id or not event_type:
            return {"status": "ignored", "reason": "missing_type_or_id"}

        if event_type in ("payment",):
            resource = self.fetch_payment(data_id)
            mp_status = str(resource.get("status") or "")
            user_id, plan_id = parse_external_reference(resource.get("external_reference"))
            event_key = f"payment:{data_id}:{mp_status}:{action}"
            is_new = self.storage.record_payment_event(
                mp_event_id=event_key,
                event_type=event_type,
                resource_id=data_id,
                status=mp_status,
                raw_payload=resource,
                user_id=user_id,
                plan_id=plan_id,
            )
            if not is_new:
                return {"status": "duplicate", "event_id": event_key}
            if user_id and plan_id:
                if mp_status == "approved":
                    payer_id = str((resource.get("payer") or {}).get("id") or "")
                    self.storage.update_user_plan(user_id, plan_id, status="active", mp_payer_id=payer_id or None)
                    return {"status": "activated", "user_id": user_id, "plan_id": plan_id}
                if mp_status in ("refunded", "charged_back", "cancelled"):
                    self.storage.update_user_plan(user_id, "free", status="cancelled")
                    return {"status": "downgraded", "user_id": user_id, "reason": mp_status}
            return {"status": "recorded", "mp_status": mp_status}

        if event_type in ("subscription_preapproval", "preapproval"):
            resource = self.fetch_preapproval(data_id)
            mp_status = str(resource.get("status") or "")
            user_id, plan_id = parse_external_reference(resource.get("external_reference"))
            event_key = f"preapproval:{data_id}:{mp_status}:{action}"
            is_new = self.storage.record_payment_event(
                mp_event_id=event_key,
                event_type=event_type,
                resource_id=data_id,
                status=mp_status,
                raw_payload=resource,
                user_id=user_id,
                plan_id=plan_id,
            )
            if not is_new:
                return {"status": "duplicate", "event_id": event_key}
            if user_id and plan_id:
                if mp_status == "authorized":
                    self.storage.update_user_plan(
                        user_id,
                        plan_id,
                        status="active",
                        mp_preapproval_id=data_id,
                        mp_payer_id=str(resource.get("payer_id") or "") or None,
                    )
                    return {"status": "activated", "user_id": user_id, "plan_id": plan_id}
                if mp_status in ("cancelled", "paused"):
                    self.storage.update_user_plan(user_id, "free", status=mp_status, mp_preapproval_id=data_id)
                    return {"status": "downgraded", "user_id": user_id, "reason": mp_status}
            return {"status": "recorded", "mp_status": mp_status}

        return {"status": "ignored", "event_type": event_type}

    def simulate_sandbox_activation(self, user_id: str, plan_id: str) -> dict[str, Any]:
        """Allow local dev testing of plan upgrades when MP_ACCESS_TOKEN is unset."""
        if self.settings.get("APP_ENV") == "production" or self.is_configured:
            raise PermissionError("Simulación deshabilitada cuando hay token o entorno de producción.")
        if plan_id not in ("free", "starter", "pro"):
            raise BillingError("Plan inválido.")
        event_key = f"sandbox:{user_id}:{plan_id}:{len(self.storage.get_admin_metrics()['recent_payment_events'])}"
        self.storage.record_payment_event(
            mp_event_id=event_key,
            event_type="sandbox_activation",
            resource_id="sandbox",
            status="approved",
            raw_payload={"user_id": user_id, "plan_id": plan_id, "mode": "sandbox"},
            user_id=user_id,
            plan_id=plan_id,
        )
        updated = self.storage.update_user_plan(user_id, plan_id, status="active")
        return {"status": "activated", "user": updated}
