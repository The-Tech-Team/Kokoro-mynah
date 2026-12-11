"""Per-principal character quotas for gated deployments.

A Supabase access token (Authorization: Bearer) identifies the caller:
/auth/v1/user verifies it and /rest/v1/subscriptions resolves the plan
from products.metadata.mynah_plan, the same join the Mynah client makes.
mk_* API tokens resolve the same way via the api_tokens table, looked up
by sha256 with the service-role key.
Requests without a token are quota'd by client IP. Authenticated
callers are charged under their plan's window but never rejected.
Chars are charged at admission, before synthesis. Disabled unless
enable_usage_gate is set.
"""

import hashlib
import sqlite3
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx
from fastapi import HTTPException, Request

from .config import settings

IDENTITY_TTL_S = 300  # token -> (user_id, plan) cache lifetime

_HOURLY = 3600
_DAILY = 86400
_PLAN_WINDOWS = {"anon": _HOURLY, "free": _HOURLY}  # paid plans quota per day

# token -> (user_id, plan, expires_at)
_plan_cache: dict[str, tuple[str, str, float]] = {}


def _plan_caps() -> dict[str, int | None]:
    return {
        "anon": settings.quota_anon_chars_per_hour,
        "free": settings.quota_free_chars_per_hour,
        "premium": settings.quota_premium_chars_per_day,
        "unlimited": None,
        "business": None,
    }


def _plan_from_row(row: dict) -> str:
    products = ((row or {}).get("prices") or {}).get("products") or {}
    plan = (products.get("metadata") or {}).get("mynah_plan")
    if plan:
        return str(plan)
    name = (products.get("name") or "").lower()
    for candidate in ("business", "unlimited", "premium"):
        if candidate in name:
            return candidate
    return "free"


def _client_ip(request: Request) -> str:
    xff = request.headers.get("x-forwarded-for")
    if xff:
        return xff.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _unauthorized() -> HTTPException:
    return HTTPException(
        status_code=401,
        detail={
            "error": "unauthorized",
            "message": "A valid access token is required",
            "type": "authentication_error",
        },
        headers={"WWW-Authenticate": "Bearer"},
    )


async def _plan_for(client: httpx.AsyncClient, uid: str, headers: dict) -> str:
    try:
        subs = await client.get(
            f"{settings.supabase_url}/rest/v1/subscriptions",
            params={
                "user_id": f"eq.{uid}",
                "status": "in.(active,trialing)",
                "select": "prices(products(name,metadata))",
            },
            headers=headers,
        )
        rows = subs.json() if subs.status_code == 200 else []
        if rows:
            return _plan_from_row(rows[0])
    except (httpx.HTTPError, ValueError):
        pass  # an unresolvable plan shouldn't block synthesis — treat as free
    return "free"


async def _resolve_jwt(client: httpx.AsyncClient, token: str) -> tuple[str, str]:
    headers = {
        "apikey": settings.supabase_anon_key,
        "Authorization": f"Bearer {token}",
    }
    r = await client.get(f"{settings.supabase_url}/auth/v1/user", headers=headers)
    if r.status_code != 200:
        raise _unauthorized()
    uid = r.json().get("id")
    return uid, await _plan_for(client, uid, headers)


async def _resolve_api_key(client: httpx.AsyncClient, token: str) -> tuple[str, str]:
    """mk_* token -> (user_id, plan) via the api_tokens table (service role)."""
    service = {
        "apikey": settings.supabase_service_role_key,
        "Authorization": f"Bearer {settings.supabase_service_role_key}",
    }
    digest = hashlib.sha256(token.encode()).hexdigest()
    r = await client.get(
        f"{settings.supabase_url}/rest/v1/api_tokens",
        params={
            "key_hash": f"eq.{digest}",
            "revoked_at": "is.null",
            "select": "id,user_id",
        },
        headers=service,
    )
    rows = r.json() if r.status_code == 200 else []
    if not rows:
        raise _unauthorized()
    row = rows[0]
    # Opportunistic last_used stamp; runs on cache miss only (~5 min cadence).
    await client.patch(
        f"{settings.supabase_url}/rest/v1/api_tokens",
        params={"id": f"eq.{row['id']}"},
        json={"last_used_at": datetime.now(timezone.utc).isoformat()},
        headers={**service, "Prefer": "return=minimal"},
    )
    return row["user_id"], await _plan_for(client, row["user_id"], service)


async def _resolve(token: str) -> tuple[str, str]:
    """Verify a Supabase JWT or mk_* API token, return (user_id, plan). 401 if invalid."""
    hit = _plan_cache.get(token)
    if hit and hit[2] > time.time():
        return hit[0], hit[1]
    async with httpx.AsyncClient(timeout=10) as client:
        if token.startswith("mk_"):
            uid, plan = await _resolve_api_key(client, token)
        else:
            uid, plan = await _resolve_jwt(client, token)
    if len(_plan_cache) > 4096:
        _plan_cache.clear()
    _plan_cache[token] = (uid, plan, time.time() + IDENTITY_TTL_S)
    return uid, plan


def _db() -> sqlite3.Connection:
    path = Path(settings.usage_db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS usage ("
        "principal TEXT, window INTEGER, bucket INTEGER, chars INTEGER, "
        "PRIMARY KEY (principal, window, bucket))"
    )
    return conn


def _charge(principal: str, window: int, chars: int, cap: int | None) -> None:
    bucket = int(time.time() // window)
    with _db() as conn:
        row = conn.execute(
            "SELECT chars FROM usage WHERE principal=? AND window=? AND bucket=?",
            (principal, window, bucket),
        ).fetchone()
        used = row[0] if row else 0
        if cap is not None and used + chars > cap:
            raise HTTPException(
                status_code=429,
                detail={
                    "error": "rate_limit_error",
                    "message": f"Quota exceeded — {cap} chars per {'hour' if window == _HOURLY else 'day'} on this plan",
                    "quota": {"cap": cap, "used": used, "window_seconds": window},
                },
            )
        conn.execute(
            "INSERT INTO usage (principal, window, bucket, chars) VALUES (?,?,?,?) "
            "ON CONFLICT (principal, window, bucket) DO UPDATE SET chars = chars + excluded.chars",
            (principal, window, bucket, chars),
        )
        conn.execute(
            "DELETE FROM usage WHERE window=? AND bucket<?", (window, bucket - 2)
        )


async def resolve_principal(request: Request) -> tuple[str, str]:
    """Caller identity for quota and ownership checks: (principal, plan).

    'user:<uid>' with the caller's plan for a valid Bearer token (JWT or
    mk_*), 'ip:<addr>'/'anon' otherwise, ('', 'anon') when the gate is
    off. Invalid tokens 401.
    """
    if not settings.enable_usage_gate:
        return "", "anon"
    scheme, _, token = request.headers.get("authorization", "").partition(" ")
    if scheme.lower() == "bearer" and token:
        uid, plan = await _resolve(token)
        return f"user:{uid}", plan
    return f"ip:{_client_ip(request)}", "anon"


async def enforce_quota(request: Request, chars: int) -> None:
    """429s anonymous callers at their quota; signed-in callers are tracked
    but never rejected. No-op unless the gate is enabled."""
    if not settings.enable_usage_gate:
        return
    principal, plan = await resolve_principal(request)
    window = _PLAN_WINDOWS.get(plan, _DAILY)
    cap = None if principal.startswith("user:") else _plan_caps().get(plan)
    _charge(principal, window, max(0, chars), cap)
