"""Gmail's per-user rate limit must not fail a whole inbox read.

A 429, or a 403 whose reason is a rate limit, means Gmail didn't carry the
request out: a read waits and asks again. Other refusals, and sends, keep
their old behaviour.
"""
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest

from sellbird.integrations import gmail
from sellbird.integrations.gmail import GmailProvider

RATE_LIMITED_403 = (
    '{"error": {"code": 403, "message": "Quota exceeded for quota metric '
    "'Total Query Cost' and limit 'Units per minute per user'\", "
    '"errors": [{"reason": "rateLimitExceeded"}]}}'
)


def provider(answers, waits):
    """A provider whose HTTP calls get ``answers`` in turn (synthetic only)."""
    calls = []

    def handle(request):
        calls.append(request)
        return answers.pop(0)

    p = GmailProvider(SimpleNamespace(), SimpleNamespace(),
                      transport=httpx.MockTransport(handle))
    p._token = AsyncMock(return_value="synthetic-token")
    return p, calls


@pytest.fixture
def waits(monkeypatch):
    slept = []

    async def fake_sleep(seconds):
        slept.append(seconds)
    monkeypatch.setattr(gmail, "_sleep", fake_sleep)
    return slept


@pytest.mark.asyncio
async def test_a_rate_limited_read_waits_and_succeeds(waits):
    p, calls = provider([
        httpx.Response(403, text=RATE_LIMITED_403),
        httpx.Response(429, headers={"Retry-After": "3"}, text="{}"),
        httpx.Response(200, json={"id": "m1"}),
    ], waits)
    assert await p._request("GET", "/messages/m1") == {"id": "m1"}
    assert len(calls) == 3
    assert len(waits) == 2 and waits[1] == 3.0


@pytest.mark.asyncio
async def test_it_gives_up_after_the_retry_budget(waits):
    answers = [httpx.Response(429, text="{}") for _ in range(gmail.RATE_LIMIT_RETRIES + 1)]
    p, calls = provider(answers, waits)
    assert await p._request("GET", "/messages/m1") is None
    assert len(calls) == gmail.RATE_LIMIT_RETRIES + 1
    assert len(waits) == gmail.RATE_LIMIT_RETRIES


@pytest.mark.asyncio
async def test_a_permission_403_is_not_retried(waits):
    p, calls = provider([
        httpx.Response(403, text='{"error": {"errors": [{"reason": "insufficientPermissions"}]}}'),
    ], waits)
    assert await p._request("GET", "/messages/m1") is None
    assert len(calls) == 1 and waits == []


@pytest.mark.asyncio
async def test_a_send_is_never_retried_here(waits):
    p, calls = provider([httpx.Response(429, text="{}")], waits)
    assert await p._request("POST", "/messages/send", sending=True, json={}) is None
    assert len(calls) == 1 and waits == []


def test_the_wait_is_capped():
    resp = httpx.Response(429, headers={"Retry-After": "3600"})
    assert gmail._rate_limit_wait(resp, 1) == gmail.RATE_LIMIT_MAX_WAIT
    backoff = gmail._rate_limit_wait(httpx.Response(429), 2)
    assert 4.0 <= backoff <= 5.0
