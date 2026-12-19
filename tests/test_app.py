import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from decimal import Decimal
from itertools import repeat

import httpx
import pytest
from fastapi import FastAPI

from llm_gateway.app import REQUEST_BYTES_LIMIT, create_app
from llm_gateway.config import Settings
from llm_gateway.models import CompletionRequest, Usage
from llm_gateway.providers import Pricing, ProviderFailure, ProviderResult

TENANTS = {"alpha": "demo-alpha-key-01", "beta": "demo-beta-key-002"}
CHAT = "/v1/chat/completions"
METRICS = "/v1/metrics"
PROMPT = {"messages": [{"role": "user", "content": "Explain queues"}]}


def credentials(tenant: str = "alpha") -> dict[str, str]:
    return {"Authorization": f"Bearer {TENANTS[tenant]}"}


@asynccontextmanager
async def client_for(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client,
    ):
        yield client


@dataclass
class Clock:
    now: float = 100

    def __call__(self) -> float:
        return self.now


class ScriptedProvider:
    model = "mock-chat"

    def __init__(
        self,
        name: str,
        *outcomes: ProviderFailure | ProviderResult,
        pricing: Pricing | None = None,
    ) -> None:
        self.name = name
        self.pricing = pricing
        self.outcomes = (
            iter(outcomes)
            if outcomes
            else repeat(
                ProviderResult(
                    "fixture response", "stop", Usage(prompt_tokens=10, completion_tokens=4)
                )
            )
        )
        self.calls = 0

    async def complete(self, request: CompletionRequest) -> ProviderResult:
        self.calls += 1
        outcome = next(self.outcomes)
        if isinstance(outcome, ProviderFailure):
            raise outcome
        return outcome


@pytest.mark.asyncio
async def test_cache_opt_in_is_scoped_and_preserves_usage_without_charging_hit() -> None:
    provider = ScriptedProvider("primary", pricing=Pricing(Decimal("2.50"), Decimal("5")))
    app = create_app(Settings(tenants=TENANTS), [provider])
    async with client_for(app) as client:
        alpha_cache = credentials() | {"X-Use-Cache": "true"}
        beta_cache = credentials("beta") | {"X-Use-Cache": "true"}
        bypass = await client.post(CHAT, headers=credentials(), json=PROMPT)
        miss = await client.post(CHAT, headers=alpha_cache, json=PROMPT)
        hit = await client.post(CHAT, headers=alpha_cache, json=PROMPT)
        beta_miss = await client.post(CHAT, headers=beta_cache, json=PROMPT)
        varied = await client.post(CHAT, headers=alpha_cache, json=PROMPT | {"temperature": 0.5})

        assert [response.status_code for response in (bypass, miss, hit, beta_miss, varied)] == [
            200
        ] * 5
        assert bypass.headers["x-gateway-cache"] == "bypass"
        assert miss.headers["x-gateway-cache"] == beta_miss.headers["x-gateway-cache"] == "miss"
        assert hit.headers["x-gateway-cache"] == "hit"
        assert hit.headers["cache-control"] == "no-store"
        assert varied.headers["x-gateway-cache"] == "bypass"
        assert hit.json()["id"] != miss.json()["id"]
        assert hit.json()["usage"] == {
            "prompt_tokens": 10,
            "completion_tokens": 4,
            "total_tokens": 14,
        }
        assert provider.calls == 4

        alpha = (await client.get(METRICS, headers=credentials())).json()
        beta = (await client.get(METRICS, headers=credentials("beta"))).json()
        assert alpha["cache_hit_rate"] == 0.5
        assert alpha["upstream_attempts"] == 3
        assert alpha["reported_completion_tokens"] == 12
        assert Decimal(alpha["estimated_cost_usd_for_priced_successes"]) == Decimal("0.000135")
        assert beta["upstream_attempts"] == 1
        assert beta["cache_hits"] == 0


@pytest.mark.asyncio
async def test_cache_expires_and_evicts_at_capacity() -> None:
    clock = Clock()
    provider = ScriptedProvider("primary")
    settings = Settings(tenants=TENANTS, cache_size=1, cache_ttl=5)
    async with client_for(create_app(settings, [provider], clock=clock)) as client:
        headers = credentials() | {"X-Use-Cache": "true"}
        first = await client.post(CHAT, headers=headers, json=PROMPT)
        clock.now += 5
        expired = await client.post(CHAT, headers=headers, json=PROMPT)
        different = await client.post(CHAT, headers=headers, json=PROMPT | {"max_tokens": 22})
        evicted = await client.post(CHAT, headers=headers, json=PROMPT)
        assert [r.headers["x-gateway-cache"] for r in [first, expired, different, evicted]] == [
            "miss"
        ] * 4
        assert provider.calls == 4


@pytest.mark.asyncio
async def test_quota_is_per_tenant_and_includes_hits_and_malformed_requests() -> None:
    clock = Clock()
    app = create_app(Settings(tenants=TENANTS, request_limit=3), clock=clock)
    async with client_for(app) as client:
        headers = credentials() | {"X-Use-Cache": "true"}
        assert (await client.post(CHAT, headers=headers, json=PROMPT)).status_code == 200
        assert (await client.post(CHAT, headers=headers, json=PROMPT)).headers[
            "x-gateway-cache"
        ] == "hit"
        assert (await client.post(CHAT, headers=headers, json={})).status_code == 422
        clock.now += 12.1
        limited = await client.post(CHAT, headers=headers, json=PROMPT)
        assert limited.status_code == 429
        assert limited.headers["retry-after"] == "48"
        assert (
            await client.post(CHAT, headers=credentials("beta"), json=PROMPT)
        ).status_code == 200
        metrics = (await client.get(METRICS, headers=credentials())).json()
        assert metrics["accepted_requests"] == 3
        assert metrics["rejected_by_rate_limit"] == 1
        clock.now = 160
        assert (await client.post(CHAT, headers=headers, json=PROMPT)).status_code == 200


@pytest.mark.asyncio
async def test_auth_bounds_and_sanitized_validation_errors() -> None:
    async def stream_large_body() -> AsyncIterator[bytes]:
        yield b"a" * REQUEST_BYTES_LIMIT
        yield b"a"

    provider = ScriptedProvider("primary")
    app = create_app(Settings(tenants=TENANTS), [provider])
    async with client_for(app) as client:
        assert (await client.get("/healthz")).json() == {"status": "ok"}
        assert (await client.get(METRICS)).status_code == 401
        assert (await client.post(CHAT, json=PROMPT)).status_code == 401
        invalid = await client.post(
            CHAT, headers=credentials(), json=PROMPT | {"unexpected": "synthetic-private-marker"}
        )
        assert invalid.status_code == 422
        assert "synthetic-private-marker" not in invalid.text
        too_large = await client.post(
            CHAT,
            headers=credentials() | {"Content-Type": "application/json"},
            content=stream_large_body(),
        )
        assert too_large.status_code == 413
        assert (await client.post(CHAT, headers=credentials(), content="hello")).status_code == 415
        assert provider.calls == 0
        schema = (await client.get("/openapi.json")).json()
        route = schema["paths"][CHAT]["post"]
        message_schema = route["requestBody"]["content"]["application/json"]["schema"]
        assert message_schema["properties"]["messages"]["items"]["title"] == "Message"
        assert route["security"] == [{"HTTPBearer": []}]


@pytest.mark.asyncio
async def test_transient_failover_is_never_cached_and_recovers_primary() -> None:
    result = ProviderResult("primary recovered", "stop", None)
    primary = ScriptedProvider("primary", ProviderFailure(transient=True), result)
    backup = ScriptedProvider("backup")
    app = create_app(Settings(tenants=TENANTS), [primary, backup])
    async with client_for(app) as client:
        headers = credentials() | {"X-Use-Cache": "true"}
        backed_up = await client.post(CHAT, headers=headers, json=PROMPT)
        recovered = await client.post(CHAT, headers=headers, json=PROMPT)
        cached = await client.post(CHAT, headers=headers, json=PROMPT)
        assert backed_up.headers["x-gateway-provider"] == "backup"
        assert recovered.headers["x-gateway-provider"] == "primary"
        assert cached.headers["x-gateway-cache"] == "hit"
        assert recovered.json()["usage"] is None
        metrics = (await client.get(METRICS, headers=credentials())).json()
        assert metrics["upstream_attempts"] == 3
        assert metrics["upstream_failures"] == 1
        assert metrics["unpriced_successes"] == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(("transient", "status", "backup_calls"), [(False, 502, 0), (True, 503, 1)])
async def test_exhaustion_and_permanent_failure(
    transient: bool, status: int, backup_calls: int
) -> None:
    primary = ScriptedProvider("primary", ProviderFailure(transient=transient))
    backup = ScriptedProvider("backup", ProviderFailure(transient=True))
    app = create_app(Settings(tenants=TENANTS), [primary, backup])
    async with client_for(app) as client:
        response = await client.post(CHAT, headers=credentials(), json=PROMPT)
        assert response.status_code == status
        assert backup.calls == backup_calls


@pytest.mark.asyncio
async def test_offline_fallback_mode_uses_no_configured_credentials() -> None:
    app = create_app(Settings(tenants=TENANTS, mode="offline-fallback"))
    async with client_for(app) as client:
        result = await client.post(CHAT, headers=credentials(), json=PROMPT)
        assert result.status_code == 200
        assert result.headers["x-gateway-provider"] == "offline-backup"
        assert result.json()["choices"][0]["message"]["content"] == "Offline reply: Explain queues"


def test_environment_requires_explicit_tenants(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("GATEWAY_TENANTS", raising=False)
    with pytest.raises(ValueError, match="set GATEWAY_TENANTS"):
        create_app()
    monkeypatch.setenv("GATEWAY_TENANTS", '{"a":"duplicate-test-key","b":"duplicate-test-key"}')
    with pytest.raises(ValueError, match="unique"):
        create_app()


@pytest.mark.asyncio
async def test_slow_request_body_expires_without_contacting_provider() -> None:
    async def slow_body() -> AsyncIterator[bytes]:
        yield b'{"messages":'
        await asyncio.Event().wait()

    provider = ScriptedProvider("primary")
    settings = Settings(tenants=TENANTS, body_timeout=0.01)
    async with client_for(create_app(settings, [provider])) as client:
        response = await client.post(
            CHAT, headers=credentials() | {"Content-Type": "application/json"}, content=slow_body()
        )
        assert response.status_code == 408
        assert provider.calls == 0
        assert (await client.post(CHAT, headers=credentials(), json=PROMPT)).status_code == 200


@pytest.mark.asyncio
async def test_compressed_request_body_is_rejected_before_consumption() -> None:
    async def unread_body() -> AsyncIterator[bytes]:
        pytest.fail("compressed request body was consumed")
        yield b""

    async with client_for(create_app(Settings(tenants=TENANTS))) as client:
        response = await client.post(
            CHAT,
            headers=credentials()
            | {"Content-Type": "application/json", "Content-Encoding": "gzip"},
            content=unread_body(),
        )
    assert response.status_code == 415
