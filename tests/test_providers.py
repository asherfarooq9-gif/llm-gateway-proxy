import asyncio
import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from decimal import Decimal

import httpx
import pytest

from llm_gateway.gateway import Gateway, GatewayBusy
from llm_gateway.models import CompletionRequest
from llm_gateway.providers import (
    ChatProvider,
    FakeProvider,
    Pricing,
    ProviderFailure,
    ProviderResult,
)

REQUEST = CompletionRequest.model_validate({"messages": [{"role": "user", "content": "Hello"}]})


@pytest.mark.asyncio
async def test_http_adapter_normalizes_usage_and_uses_configured_destination() -> None:
    def upstream(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://api.openai.com/v1/chat/completions"
        assert request.headers["authorization"].startswith("Bearer ")
        assert json.loads(request.content)["model"] == "configured-model"
        return httpx.Response(
            200,
            json={
                "choices": [{"message": {"content": "hello"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6},
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        provider = ChatProvider("openai", "configured-model", client, "offline-fixture")
        completion = await provider.complete(REQUEST)
        assert completion.text == "hello"
        assert completion.usage is not None
        assert completion.usage.total_tokens == 6


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "transient"), [(302, False), (400, False), (401, False), (429, True), (503, True)]
)
async def test_http_status_classification_and_no_redirects(status: int, transient: bool) -> None:
    def upstream(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "api.groq.com"
        return httpx.Response(status, headers={"Location": "https://example.invalid/"})

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(upstream), follow_redirects=True
    ) as client:
        provider = ChatProvider("groq", "configured-model", client, "offline-fixture")
        with pytest.raises(ProviderFailure) as error:
            await provider.complete(REQUEST)
    assert error.value.transient is transient


@pytest.mark.asyncio
@pytest.mark.parametrize("body", [b"invalid json", b" " * (256 * 1024 + 1)])
async def test_adapter_rejects_invalid_or_oversized_upstream_payload(body: bytes) -> None:
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, content=body))
    ) as client:
        provider = ChatProvider("openai", "configured-model", client, "offline-fixture")
        with pytest.raises(ProviderFailure) as error:
            await provider.complete(REQUEST)
    assert error.value.transient is False


@dataclass
class BlockingProvider:
    entered: asyncio.Event
    release: asyncio.Event
    name: str = "blocking"
    model: str = "blocking-model"
    pricing: Pricing | None = None

    async def complete(self, request: CompletionRequest) -> ProviderResult:
        self.entered.set()
        await self.release.wait()
        return ProviderResult("released", "stop", None)


@pytest.mark.asyncio
async def test_in_flight_limit_releases_capacity_after_cancellation() -> None:
    entered = asyncio.Event()
    release = asyncio.Event()
    gateway = Gateway(
        [BlockingProvider(entered, release)],
        request_limit=2,
        cache_size=0,
        cache_ttl=60,
        max_in_flight=1,
        provider_timeout=1,
    )
    task = asyncio.create_task(gateway.complete("one", REQUEST, use_cache=False))
    await asyncio.wait_for(entered.wait(), timeout=1)
    with pytest.raises(GatewayBusy):
        await gateway.complete("two", REQUEST, use_cache=False)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert gateway.metrics("one").upstream_cancelled == 1
    release.set()
    answer, _ = await gateway.complete("two", REQUEST, use_cache=False)
    assert answer.result.text == "released"


@pytest.mark.asyncio
async def test_provider_deadline_falls_back() -> None:
    primary = BlockingProvider(asyncio.Event(), asyncio.Event())
    gateway = Gateway(
        [primary, FakeProvider("backup")],
        request_limit=2,
        cache_size=0,
        cache_ttl=60,
        max_in_flight=1,
        provider_timeout=0.01,
    )
    answer, _ = await gateway.complete("one", REQUEST, use_cache=False)
    assert primary.entered.is_set()
    assert answer.provider == "backup"
    assert gateway.metrics("one").upstream_failures == 1


@pytest.mark.parametrize(
    ("input_price", "output_price"), [("NaN", "2"), ("1", "-3"), ("1e-9", "1")]
)
def test_pricing_validates_bounds(input_price: str, output_price: str) -> None:
    with pytest.raises(ValueError):
        Pricing(Decimal(input_price), Decimal(output_price))


@pytest.mark.asyncio
async def test_http_adapter_rejects_encoded_response_before_decoding() -> None:
    class UnreadStream(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            pytest.fail("compressed upstream response body was consumed")
            yield b""

    def upstream(request: httpx.Request) -> httpx.Response:
        assert request.headers["Accept-Encoding"] == "identity"
        return httpx.Response(200, headers={"Content-Encoding": "gzip"}, stream=UnreadStream())

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:
        provider = ChatProvider("openai", "configured-model", client, "offline-fixture")
        with pytest.raises(ProviderFailure) as error:
            await provider.complete(REQUEST)
    assert error.value.transient is False
