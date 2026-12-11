"""Usage gate: anonymous IP quotas, Supabase-identified plans, and window rollover."""

import time
from unittest.mock import MagicMock, patch

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from api.src.core import usage_gate
from api.src.core.config import settings


def make_request(headers=None, client_ip="1.2.3.4"):
    return Request(
        {
            "type": "http",
            "method": "POST",
            "headers": [
                (k.lower().encode(), v.encode()) for k, v in (headers or {}).items()
            ],
            "client": (client_ip, 0),
        }
    )


@pytest.fixture
def gate(tmp_path):
    saved = (
        settings.enable_usage_gate,
        settings.usage_db_path,
        settings.quota_anon_chars_per_hour,
        settings.quota_free_chars_per_hour,
        settings.quota_premium_chars_per_day,
        settings.supabase_url,
        settings.supabase_anon_key,
        settings.supabase_service_role_key,
    )
    settings.enable_usage_gate = True
    settings.usage_db_path = str(tmp_path / "usage.db")
    settings.quota_anon_chars_per_hour = 100
    settings.quota_free_chars_per_hour = 100
    settings.quota_premium_chars_per_day = 100
    settings.supabase_url = "https://proj.supabase.co"
    settings.supabase_anon_key = "anon-key"
    usage_gate._plan_cache.clear()
    yield settings
    (
        settings.enable_usage_gate,
        settings.usage_db_path,
        settings.quota_anon_chars_per_hour,
        settings.quota_free_chars_per_hour,
        settings.quota_premium_chars_per_day,
        settings.supabase_url,
        settings.supabase_anon_key,
        settings.supabase_service_role_key,
    ) = saved
    usage_gate._plan_cache.clear()


class FakeHTTP:
    """Stand-in for httpx.AsyncClient routing on a url substring."""

    def __init__(self, responses):
        self.responses = responses
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def get(self, url, headers=None, params=None):
        self.calls.append(url)
        for frag, (status, payload) in self.responses.items():
            if frag in url:
                r = MagicMock()
                r.status_code = status
                r.json = lambda: payload
                return r
        r = MagicMock()
        r.status_code = 404
        r.json = lambda: {}
        return r

    async def patch(self, url, headers=None, params=None, json=None):
        self.calls.append(url)
        r = MagicMock()
        r.status_code = 204
        r.json = lambda: None
        return r


def authed(plan_or_subs, user_id="u-1", user_status=200):
    """FakeHTTP wired to Supabase's two lookups."""
    subs = (
        plan_or_subs
        if isinstance(plan_or_subs, list)
        else [
            {
                "prices": {
                    "products": {"metadata": {"mynah_plan": plan_or_subs}, "name": ""}
                }
            }
        ]
        if plan_or_subs
        else []
    )
    return FakeHTTP(
        {
            "/auth/v1/user": (
                user_status,
                {"id": user_id} if user_status == 200 else {},
            ),
            "/rest/v1/subscriptions": (200, subs),
        }
    )


@pytest.mark.asyncio
async def test_disabled_gate_is_noop(gate):
    settings.enable_usage_gate = False
    await usage_gate.enforce_quota(make_request(), 10_000)


@pytest.mark.asyncio
async def test_anon_charged_per_ip(gate):
    await usage_gate.enforce_quota(make_request(), 60)
    await usage_gate.enforce_quota(make_request(), 40)
    with pytest.raises(HTTPException) as e:
        await usage_gate.enforce_quota(make_request(), 1)
    assert e.value.status_code == 429
    # a different IP has its own bucket
    await usage_gate.enforce_quota(make_request(client_ip="9.9.9.9"), 60)


@pytest.mark.asyncio
async def test_anon_uses_forwarded_for(gate):
    req = make_request(headers={"x-forwarded-for": "8.8.8.8, 10.0.0.1"})
    await usage_gate.enforce_quota(req, 60)
    with pytest.raises(HTTPException):
        await usage_gate.enforce_quota(req, 50)


@pytest.mark.asyncio
async def test_quota_rolls_over_next_window(gate):
    await usage_gate.enforce_quota(make_request(), 100)
    fake_time = MagicMock(wraps=usage_gate.time)
    fake_time.time.return_value = time.time() + 3601
    with patch.object(usage_gate, "time", fake_time):
        await usage_gate.enforce_quota(make_request(), 100)


def _charged(principal: str, window: int) -> int:
    with usage_gate._db() as conn:
        row = conn.execute(
            "SELECT chars FROM usage WHERE principal=? AND window=?",
            (principal, window),
        ).fetchone()
        return row[0] if row else 0


@pytest.mark.asyncio
async def test_bearer_resolves_plan_and_caches(gate):
    http = authed("premium")
    req = make_request(headers={"authorization": "Bearer tok"})
    with patch.object(usage_gate.httpx, "AsyncClient", lambda **kw: http):
        await usage_gate.enforce_quota(req, 60)
        await usage_gate.enforce_quota(req, 40)
        await usage_gate.enforce_quota(req, 1)  # over cap: tracked, not rejected
    assert sum("/auth/v1/user" in c for c in http.calls) == 1
    assert _charged("user:u-1", usage_gate._DAILY) == 101


@pytest.mark.asyncio
async def test_unlimited_plan_uncapped(gate):
    http = authed("unlimited")
    req = make_request(headers={"authorization": "Bearer tok"})
    with patch.object(usage_gate.httpx, "AsyncClient", lambda **kw: http):
        await usage_gate.enforce_quota(req, 10_000_000)


@pytest.mark.asyncio
async def test_plan_falls_back_to_product_name(gate):
    subs = [{"prices": {"products": {"metadata": {}, "name": "Mynah Business tier"}}}]
    assert usage_gate._plan_from_row(subs[0]) == "business"


@pytest.mark.asyncio
async def test_invalid_token_401s(gate):
    http = authed(None, user_status=401)
    req = make_request(headers={"authorization": "Bearer stale"})
    with patch.object(usage_gate.httpx, "AsyncClient", lambda **kw: http):
        with pytest.raises(HTTPException) as e:
            await usage_gate.enforce_quota(req, 1)
    assert e.value.status_code == 401


@pytest.mark.asyncio
async def test_mk_token_resolves_via_api_tokens(gate):
    settings.supabase_service_role_key = "svc-key"
    http = FakeHTTP(
        {
            "/rest/v1/api_tokens": (200, [{"id": "t-1", "user_id": "u-9"}]),
            "/rest/v1/subscriptions": (
                200,
                [{"prices": {"products": {"metadata": {"mynah_plan": "premium"}}}}],
            ),
        }
    )
    req = make_request(headers={"authorization": "Bearer mk_abc123"})
    with patch.object(usage_gate.httpx, "AsyncClient", lambda **kw: http):
        await usage_gate.enforce_quota(req, 10)
    assert _charged("user:u-9", usage_gate._DAILY) == 10
    assert not any("/auth/v1/user" in c for c in http.calls)


@pytest.mark.asyncio
async def test_mk_token_unknown_401s(gate):
    settings.supabase_service_role_key = "svc-key"
    http = FakeHTTP({"/rest/v1/api_tokens": (200, [])})
    req = make_request(headers={"authorization": "Bearer mk_bogus"})
    with patch.object(usage_gate.httpx, "AsyncClient", lambda **kw: http):
        with pytest.raises(HTTPException) as e:
            await usage_gate.enforce_quota(req, 1)
    assert e.value.status_code == 401


@pytest.mark.asyncio
async def test_free_plan_tracked_not_blocked(gate):
    http = authed([])  # no subscription rows -> free
    req = make_request(headers={"authorization": "Bearer tok"})
    with patch.object(usage_gate.httpx, "AsyncClient", lambda **kw: http):
        await usage_gate.enforce_quota(req, 100)
        await usage_gate.enforce_quota(req, 1)  # over the hourly cap, still allowed
    assert _charged("user:u-1", usage_gate._HOURLY) == 101
