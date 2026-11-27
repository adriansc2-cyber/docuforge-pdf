"""Configuration and plan definitions for DocuForge PDF Micro-SaaS."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


BASE_DIR = Path(__file__).resolve().parent.parent


@dataclass(frozen=True)
class PlanConfig:
    id: str
    name: str
    monthly_quota: int
    price_amount: float
    currency: str
    description: str
    features: tuple[str, ...]


PLANS: dict[str, PlanConfig] = {
    "free": PlanConfig(
        id="free",
        name="Free",
        monthly_quota=50,
        price_amount=0.0,
        currency="ARS",
        description="Ideal para probar e integrar la API.",
        features=(
            "50 PDFs por mes",
            "Plantillas JSON (Factura, Recibo, Reporte)",
            "HTML a PDF estándar",
            "1 API Key activa",
        ),
    ),
    "starter": PlanConfig(
        id="starter",
        name="Starter",
        monthly_quota=1500,
        price_amount=15000.0,
        currency="ARS",
        description="Para apps en producción y pequeños comercios.",
        features=(
            "1.500 PDFs por mes",
            "Todas las plantillas + HTML/CSS",
            "Hasta 5 API Keys",
            "Prioridad en cola de renderizado",
        ),
    ),
    "pro": PlanConfig(
        id="pro",
        name="Pro",
        monthly_quota=10000,
        price_amount=39000.0,
        currency="ARS",
        description="Alto volumen para SaaS, ERPs y agencias.",
        features=(
            "10.000 PDFs por mes",
            "Plantillas + HTML/CSS ilimitado",
            "API Keys ilimitadas",
            "Soporte de webhooks de uso",
        ),
    ),
}


def load_settings() -> dict[str, str]:
    """Load runtime settings from environment variables with safe defaults."""
    db_default = str(BASE_DIR / "data" / "docuforge.db")
    return {
        "APP_NAME": os.getenv("APP_NAME", "DocuForge PDF"),
        "APP_ENV": os.getenv("APP_ENV", "development"),
        "BASE_URL": os.getenv("BASE_URL", "http://127.0.0.1:8000").rstrip("/"),
        "SECRET_KEY": os.getenv("SECRET_KEY", "dev-insecure-change-me-in-production"),
        "ADMIN_SECRET": os.getenv("ADMIN_SECRET", "dev-admin-change-me"),
        "DATABASE_PATH": os.getenv("DATABASE_PATH", db_default),
        "MP_ACCESS_TOKEN": os.getenv("MP_ACCESS_TOKEN", ""),
        "MP_WEBHOOK_SECRET": os.getenv("MP_WEBHOOK_SECRET", ""),
        "MP_CURRENCY": os.getenv("MP_CURRENCY", "ARS"),
        "MP_STARTER_PRICE": os.getenv("MP_STARTER_PRICE", "15000"),
        "MP_PRO_PRICE": os.getenv("MP_PRO_PRICE", "39000"),
        "RAPIDAPI_PROXY_SECRET": os.getenv("RAPIDAPI_PROXY_SECRET", ""),
        "FREE_TOOL_DAILY_LIMIT": os.getenv("FREE_TOOL_DAILY_LIMIT", "10"),
        "PDF_BACKEND": os.getenv("PDF_BACKEND", "auto"),
    }


def get_plan(plan_id: str) -> PlanConfig:
    """Return a plan config, falling back to 'free' if unknown."""
    return PLANS.get(plan_id, PLANS["free"])


def get_plan_price(plan_id: str, settings: dict[str, str] | None = None) -> tuple[float, str]:
    """Resolve effective plan price and currency using env overrides."""
    s = settings or load_settings()
    currency = s.get("MP_CURRENCY", "ARS")
    if plan_id == "starter":
        return float(s.get("MP_STARTER_PRICE", "15000")), currency
    if plan_id == "pro":
        return float(s.get("MP_PRO_PRICE", "39000")), currency
    return 0.0, currency
