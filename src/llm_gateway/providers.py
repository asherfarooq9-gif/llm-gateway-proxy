import json
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Literal, Protocol

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from llm_gateway.models import CompletionRequest, Usage

RESPONSE_BYTES_LIMIT = 256 * 1024
PROVIDER_URLS = {
    "openai": "https://api.openai.com/v1/chat/completions",
    "groq": "https://api.groq.com/openai/v1/chat/completions",
}


@dataclass(frozen=True)
class Pricing:
    input_per_million: Decimal
    output_per_million: Decimal

    def __post_init__(self) -> None:
        for price in (self.input_per_million, self.output_per_million):
            if not price.is_finite() or not 0 <= price <= 10**6:
                raise ValueError("provider prices must be finite and between 0 and 1,000,000")
            if price.as_tuple().exponent < -8:
                raise ValueError("provider prices support up to eight decimal places")

    def estimate(self, usage: Usage) -> Decimal:
        return (
            self.input_per_million * usage.prompt_tokens
            + self.output_per_million * usage.completion_tokens
        ) / 10**6


@dataclass(frozen=True)
class ProviderResult:
    text: str
    finish_reason: Literal["stop", "length"]
    usage: Usage | None


class ProviderFailure(Exception):
    def __init__(self, *, transient: bool) -> None:
        super().__init__("upstream provider failed")
        self.transient = transient


class Provider(Protocol):
    name: str
    model: str
    pricing: Pricing | None

    async def complete(self, request: CompletionRequest) -> ProviderResult: ...


@dataclass(frozen=True)
class FakeProvider:
    name: str
    model: str = "fake-word-echo"
    pricing: Pricing = Pricing(Decimal(0), Decimal(0))
    fail_transiently: bool = False

    async def complete(self, request: CompletionRequest) -> ProviderResult:
        if self.fail_transiently:
            raise ProviderFailure(transient=True)
        words = ("Offline reply: " + request.messages[-1].content).split()
        output = words[: request.max_tokens]
        return ProviderResult(
            text=" ".join(output),
            finish_reason="stop" if len(output) == len(words) else "length",
            usage=Usage(
                prompt_tokens=sum(len(message.content.split()) for message in request.messages),
                completion_tokens=len(output),
            ),
        )


class _UpstreamMessage(BaseModel):
    model_config = ConfigDict(strict=True)
    content: str = Field(min_length=1, max_length=32_000)


class _UpstreamChoice(BaseModel):
    message: _UpstreamMessage
    finish_reason: Literal["stop", "length"]


class _UpstreamCompletion(BaseModel):
    choices: list[_UpstreamChoice] = Field(min_length=1, max_length=1)
    usage: Usage | None = None


@dataclass(frozen=True)
class ChatProvider:
    name: str
    model: str
    client: httpx.AsyncClient
    api_key: str = field(repr=False)
    pricing: Pricing | None = None

    async def complete(self, request: CompletionRequest) -> ProviderResult:
        try:
            async with self.client.stream(
                "POST",
                PROVIDER_URLS[self.name],
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "Accept-Encoding": "identity",
                },
                json=request.model_dump(mode="json") | {"model": self.model},
                follow_redirects=False,
            ) as response:
                status = response.status_code
                if not response.is_success:
                    raise ProviderFailure(transient=status in {408, 429} or status >= 500)
                encoding = response.headers.get("Content-Encoding", "identity").strip().lower()
                if encoding != "identity":
                    raise ProviderFailure(transient=False)
                data = bytearray()
                async for chunk in response.aiter_bytes(chunk_size=8192):
                    if len(data) + len(chunk) > RESPONSE_BYTES_LIMIT:
                        raise ProviderFailure(transient=False)
                    data.extend(chunk)
        except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError):
            raise ProviderFailure(transient=True) from None
        except httpx.HTTPError:
            raise ProviderFailure(transient=False) from None

        try:
            result = _UpstreamCompletion.model_validate(json.loads(data))
        except (ValidationError, ValueError, RecursionError):
            raise ProviderFailure(transient=False) from None
        choice = result.choices[0]
        return ProviderResult(
            text=choice.message.content, finish_reason=choice.finish_reason, usage=result.usage
        )
