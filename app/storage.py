"""SQLite persistence layer for users, API keys, usage metering and idempotent payment events."""

from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator

from app.config import get_plan


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso_now() -> str:
    return _utc_now().isoformat()


def _month_start_iso() -> str:
    now = _utc_now()
    return now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).isoformat()


def hash_api_key(raw_key: str) -> str:
    """Return SHA-256 hex digest of an API key."""
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


class Storage:
    """Thread-safe SQLite store for DocuForge PDF."""

    def __init__(self, db_path: str) -> None:
        self.db_path = db_path
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self.init_db()

    @contextmanager
    def connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(self.db_path, timeout=15.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            yield conn
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()

    def init_db(self) -> None:
        with self.connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS users (
                    id TEXT PRIMARY KEY,
                    email TEXT UNIQUE NOT NULL,
                    name TEXT NOT NULL DEFAULT '',
                    plan_id TEXT NOT NULL DEFAULT 'free',
                    status TEXT NOT NULL DEFAULT 'active',
                    mp_preapproval_id TEXT,
                    mp_payer_id TEXT,
                    period_start TEXT NOT NULL,
                    period_end TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS api_keys (
                    id TEXT PRIMARY KEY,
                    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    name TEXT NOT NULL,
                    key_prefix TEXT NOT NULL,
                    key_hash TEXT UNIQUE NOT NULL,
                    is_active INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL,
                    last_used_at TEXT
                );

                CREATE INDEX IF NOT EXISTS idx_api_keys_hash ON api_keys(key_hash);
                CREATE INDEX IF NOT EXISTS idx_api_keys_user ON api_keys(user_id);

                CREATE TABLE IF NOT EXISTS usage_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                    api_key_id TEXT,
                    endpoint TEXT NOT NULL,
                    template TEXT,
                    bytes_generated INTEGER NOT NULL DEFAULT 0,
                    duration_ms INTEGER NOT NULL DEFAULT 0,
                    status_code INTEGER NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_usage_user_date ON usage_logs(user_id, created_at);

                CREATE TABLE IF NOT EXISTS payment_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    mp_event_id TEXT UNIQUE NOT NULL,
                    event_type TEXT NOT NULL,
                    resource_id TEXT NOT NULL,
                    user_id TEXT,
                    plan_id TEXT,
                    status TEXT NOT NULL,
                    raw_payload TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS public_rate_limits (
                    ip_hash TEXT NOT NULL,
                    day TEXT NOT NULL,
                    count INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY (ip_hash, day)
                );
                """
            )

    def get_user_by_id(self, user_id: str) -> dict[str, Any] | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
            return dict(row) if row else None

    def get_user_by_email(self, email: str) -> dict[str, Any] | None:
        normalized = email.strip().lower()
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM users WHERE email = ?", (normalized,)).fetchone()
            return dict(row) if row else None

    def register_or_get_user(self, email: str, name: str = "") -> tuple[dict[str, Any], bool, str | None]:
        """Get existing user or create a new user with an initial API key.

        Returns (user_dict, created, raw_initial_key_or_none).
        """
        normalized = email.strip().lower()
        if not normalized or "@" not in normalized:
            raise ValueError("Email inválido.")

        existing = self.get_user_by_email(normalized)
        if existing:
            return existing, False, None

        now = _iso_now()
        user_id = str(uuid.uuid4())
        display_name = (name or normalized.split("@")[0]).strip()
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO users (id, email, name, plan_id, status, period_start, created_at, updated_at)
                VALUES (?, ?, ?, 'free', 'active', ?, ?, ?)
                """,
                (user_id, normalized, display_name, _month_start_iso(), now, now),
            )
        user = self.get_user_by_id(user_id)
        assert user is not None
        _, raw_key = self.create_api_key(user_id, name="Default Key")
        return user, True, raw_key

    def create_api_key(self, user_id: str, name: str = "API Key") -> tuple[dict[str, Any], str]:
        user = self.get_user_by_id(user_id)
        if not user:
            raise ValueError("Usuario no encontrado.")

        max_keys = {"free": 1, "starter": 5, "pro": 50}.get(user["plan_id"], 1)
        with self.connect() as conn:
            active_count = conn.execute(
                "SELECT COUNT(*) AS cnt FROM api_keys WHERE user_id = ? AND is_active = 1",
                (user_id,),
            ).fetchone()["cnt"]
            if active_count >= max_keys:
                raise ValueError(
                    f"Límite de API Keys activas alcanzado ({active_count}/{max_keys}) para el plan {user['plan_id']}."
                )

            raw_key = f"df_live_{secrets.token_urlsafe(24)}"
            key_id = str(uuid.uuid4())
            key_prefix = raw_key[:15] + "..."
            now = _iso_now()
            conn.execute(
                """
                INSERT INTO api_keys (id, user_id, name, key_prefix, key_hash, is_active, created_at)
                VALUES (?, ?, ?, ?, ?, 1, ?)
                """,
                (key_id, user_id, name.strip() or "API Key", key_prefix, hash_api_key(raw_key), now),
            )
            row = conn.execute(
                "SELECT id, user_id, name, key_prefix, is_active, created_at, last_used_at FROM api_keys WHERE id = ?",
                (key_id,),
            ).fetchone()
            return dict(row), raw_key

    def list_api_keys(self, user_id: str) -> list[dict[str, Any]]:
        with self.connect() as conn:
            rows = conn.execute(
                """
                SELECT id, user_id, name, key_prefix, is_active, created_at, last_used_at
                FROM api_keys
                WHERE user_id = ?
                ORDER BY created_at DESC
                """,
                (user_id,),
            ).fetchall()
            return [dict(r) for r in rows]

    def revoke_api_key(self, user_id: str, key_id: str) -> bool:
        with self.connect() as conn:
            cur = conn.execute(
                "UPDATE api_keys SET is_active = 0 WHERE id = ? AND user_id = ? AND is_active = 1",
                (key_id, user_id),
            )
            return cur.rowcount > 0

    def authenticate_api_key(self, raw_key: str) -> tuple[dict[str, Any], dict[str, Any]] | None:
        if not raw_key or not raw_key.startswith("df_live_"):
            return None
        digest = hash_api_key(raw_key.strip())
        now = _iso_now()
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT k.id AS key_id, k.user_id, k.name AS key_name, k.key_prefix, k.is_active,
                       u.id, u.email, u.name, u.plan_id, u.status, u.period_start, u.period_end
                FROM api_keys k
                JOIN users u ON u.id = k.user_id
                WHERE k.key_hash = ? AND k.is_active = 1
                """,
                (digest,),
            ).fetchone()
            if not row:
                return None
            conn.execute("UPDATE api_keys SET last_used_at = ? WHERE id = ?", (now, row["key_id"]))
            user = {
                "id": row["id"],
                "email": row["email"],
                "name": row["name"],
                "plan_id": row["plan_id"],
                "status": row["status"],
                "period_start": row["period_start"],
                "period_end": row["period_end"],
            }
            key_info = {
                "id": row["key_id"],
                "name": row["key_name"],
                "key_prefix": row["key_prefix"],
            }
            return user, key_info

    def get_monthly_usage(self, user_id: str) -> int:
        user = self.get_user_by_id(user_id)
        if not user:
            return 0
        # Expire paid plans automatically if period_end passed without renewal
        effective_plan = self._resolve_effective_plan(user)
        since = max(_month_start_iso(), user["period_start"]) if effective_plan != "free" else _month_start_iso()
        with self.connect() as conn:
            row = conn.execute(
                """
                SELECT COUNT(*) AS cnt
                FROM usage_logs
                WHERE user_id = ? AND status_code = 200 AND created_at >= ?
                """,
                (user_id, since),
            ).fetchone()
            return int(row["cnt"])

    def _resolve_effective_plan(self, user: dict[str, Any]) -> str:
        plan_id = user.get("plan_id", "free")
        if plan_id == "free":
            return "free"
        if user.get("status") != "active":
            return "free"
        period_end = user.get("period_end")
        if period_end:
            try:
                end_dt = datetime.fromisoformat(period_end)
                if end_dt < _utc_now():
                    return "free"
            except ValueError:
                pass
        return plan_id

    def check_quota(self, user_id: str) -> dict[str, Any]:
        user = self.get_user_by_id(user_id)
        if not user:
            raise ValueError("Usuario no encontrado.")
        effective_plan_id = self._resolve_effective_plan(user)
        plan = get_plan(effective_plan_id)
        used = self.get_monthly_usage(user_id)
        return {
            "allowed": used < plan.monthly_quota,
            "used": used,
            "limit": plan.monthly_quota,
            "remaining": max(0, plan.monthly_quota - used),
            "plan_id": plan.id,
            "plan_name": plan.name,
        }

    def record_usage(
        self,
        user_id: str,
        endpoint: str,
        status_code: int,
        bytes_generated: int = 0,
        duration_ms: int = 0,
        api_key_id: str | None = None,
        template: str | None = None,
    ) -> None:
        with self.connect() as conn:
            conn.execute(
                """
                INSERT INTO usage_logs (user_id, api_key_id, endpoint, template, bytes_generated, duration_ms, status_code, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (user_id, api_key_id, endpoint, template, bytes_generated, duration_ms, status_code, _iso_now()),
            )

    def update_user_plan(
        self,
        user_id: str,
        plan_id: str,
        status: str = "active",
        mp_preapproval_id: str | None = None,
        mp_payer_id: str | None = None,
        period_days: int = 32,
    ) -> dict[str, Any] | None:
        now_dt = _utc_now()
        now = now_dt.isoformat()
        period_end = (now_dt + timedelta(days=period_days)).isoformat() if plan_id != "free" and status == "active" else None
        with self.connect() as conn:
            conn.execute(
                """
                UPDATE users
                SET plan_id = ?,
                    status = ?,
                    mp_preapproval_id = COALESCE(?, mp_preapproval_id),
                    mp_payer_id = COALESCE(?, mp_payer_id),
                    period_start = ?,
                    period_end = ?,
                    updated_at = ?
                WHERE id = ?
                """,
                (plan_id, status, mp_preapproval_id, mp_payer_id, now, period_end, now, user_id),
            )
        return self.get_user_by_id(user_id)

    def record_payment_event(
        self,
        mp_event_id: str,
        event_type: str,
        resource_id: str,
        status: str,
        raw_payload: dict[str, Any],
        user_id: str | None = None,
        plan_id: str | None = None,
    ) -> bool:
        """Store payment event idempotently. Returns True if newly recorded, False if duplicate."""
        with self.connect() as conn:
            try:
                conn.execute(
                    """
                    INSERT INTO payment_events (mp_event_id, event_type, resource_id, user_id, plan_id, status, raw_payload, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        mp_event_id,
                        event_type,
                        resource_id,
                        user_id,
                        plan_id,
                        status,
                        json.dumps(raw_payload, ensure_ascii=False),
                        _iso_now(),
                    ),
                )
                return True
            except sqlite3.IntegrityError:
                return False

    def get_admin_metrics(self) -> dict[str, Any]:
        month_start = _month_start_iso()
        with self.connect() as conn:
            users_by_plan = {
                r["plan_id"]: r["cnt"]
                for r in conn.execute("SELECT plan_id, COUNT(*) AS cnt FROM users GROUP BY plan_id").fetchall()
            }
            pdfs_month = conn.execute(
                "SELECT COUNT(*) AS cnt FROM usage_logs WHERE status_code = 200 AND created_at >= ?",
                (month_start,),
            ).fetchone()["cnt"]
            recent_events = [
                dict(r)
                for r in conn.execute(
                    "SELECT mp_event_id, event_type, resource_id, user_id, plan_id, status, created_at "
                    "FROM payment_events ORDER BY id DESC LIMIT 15"
                ).fetchall()
            ]
            return {
                "users_by_plan": users_by_plan,
                "total_users": sum(users_by_plan.values()),
                "pdfs_this_month": pdfs_month,
                "recent_payment_events": recent_events,
            }

    def consume_public_tool_quota(self, client_ip: str, daily_limit: int) -> bool:
        """Increment daily usage for no-login SEO tools; return False if limit reached."""
        ip_hash = hashlib.sha256((client_ip or "unknown").encode("utf-8")).hexdigest()[:24]
        day = _utc_now().strftime("%Y-%m-%d")
        with self.connect() as conn:
            row = conn.execute(
                "SELECT count FROM public_rate_limits WHERE ip_hash = ? AND day = ?",
                (ip_hash, day),
            ).fetchone()
            current = int(row["count"]) if row else 0
            if current >= daily_limit:
                return False
            conn.execute(
                """
                INSERT INTO public_rate_limits (ip_hash, day, count) VALUES (?, ?, 1)
                ON CONFLICT(ip_hash, day) DO UPDATE SET count = count + 1
                """,
                (ip_hash, day),
            )
            return True
