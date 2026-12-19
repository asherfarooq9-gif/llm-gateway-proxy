import asyncio
from collections import OrderedDict, deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from decimal import Decimal
from hashlib import sha256
from math import ceil
from time import monotonic

from llm_gateway.models import CompletionRequest
from llm_gateway.providers import Provider, ProviderFailure, ProviderResult

WINDOW_SECONDS = 60


class RateLimited(Exception):
    def __init__(self, retry_after: int) -> None:
        self.retry_after = retry_after


class GatewayBusy(Exception):
    """The gateway reached its upstream concurrency limit."""


class UpstreamUnavailable(Exception):
    """All attempted upstream completions failed transiently."""


class UpstreamRejected(Exception):
    """A provider returned a non-transient failure."""


@dataclass(frozen=True)
class Answer:
    provider: str
    model: str
    result: ProviderResult


@dataclass
class Metrics:
    accepted_requests: int = 0
    rejected_by_rate_limit: int = 0
    cache_hits: int = 0
    cache_misses: int = 0
    upstream_attempts: int = 0
    upstream_failures: int = 0
    upstream_cancelled: int = 0
    upstream_successes: int = 0
    unpriced_successes: int = 0
    reported_prompt_tokens: int = 0
    reported_completion_tokens: int = 0
    estimated_cost: Decimal = Decimal(0)

    def record_success(self, provider: Provider, result: ProviderResult) -> None:
        self.upstream_successes += 1
        usage = result.usage
        if usage is not None:
            self.reported_prompt_tokens += usage.prompt_tokens
            self.reported_completion_tokens += usage.completion_tokens
        if usage is None or provider.pricing is None:
            self.unpriced_successes += 1
            return
        self.estimated_cost += provider.pricing.estimate(usage)

    def snapshot(self) -> dict[str, str | int | float | None]:
        cache_lookups = self.cache_hits + self.cache_misses
        return {
            "accepted_requests": self.accepted_requests,
            "rejected_by_rate_limit": self.rejected_by_rate_limit,
            "cache_hits": self.cache_hits,
            "cache_misses": self.cache_misses,
            "cache_hit_rate": self.cache_hits / cache_lookups if cache_lookups else None,
            "upstream_attempts": self.upstream_attempts,
            "upstream_failures": self.upstream_failures,
            "upstream_cancelled": self.upstream_cancelled,
            "upstream_successes": self.upstream_successes,
            "unpriced_successes": self.unpriced_successes,
            "reported_prompt_tokens": self.reported_prompt_tokens,
            "reported_completion_tokens": self.reported_completion_tokens,
            "estimated_cost_usd_for_priced_successes": format(self.estimated_cost, "f"),
        }


class Gateway:
    def __init__(
        self,
        providers: Sequence[Provider],
        *,
        request_limit: int,
        cache_size: int,
        cache_ttl: int,
        max_in_flight: int,
        provider_timeout: float,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        if not providers:
            raise ValueError("at least one provider is required")
        self.providers = tuple(providers)
        self.request_limit = request_limit
        self.cache_size = cache_size
        self.cache_ttl = cache_ttl
        self.max_in_flight = max_in_flight
        self.provider_timeout = provider_timeout
        self.clock = clock
        self._in_flight = 0
        self._requests: dict[str, deque[float]] = {}
        self._metrics: dict[str, Metrics] = {}
        self._cache: OrderedDict[tuple[str, bytes], tuple[float, Answer]] = OrderedDict()

    def metrics(self, tenant: str) -> Metrics:
        return self._metrics.setdefault(tenant, Metrics())

    def admit(self, tenant: str) -> None:
        now = self.clock()
        requests = self._requests.setdefault(tenant, deque())
        while requests and requests[0] <= now - WINDOW_SECONDS:
            requests.popleft()
        metrics = self.metrics(tenant)
        if len(requests) >= self.request_limit:
            metrics.rejected_by_rate_limit += 1
            raise RateLimited(max(1, ceil(WINDOW_SECONDS - now + requests[0])))
        requests.append(now)
        metrics.accepted_requests += 1

    def _lookup(self, key: tuple[str, bytes]) -> Answer | None:
        entry = self._cache.get(key)
        if entry is None:
            return None
        expires_at, answer = entry
        if expires_at <= self.clock():
            del self._cache[key]
            return None
        self._cache.move_to_end(key)
        return answer

    def _store(self, key: tuple[str, bytes], answer: Answer) -> None:
        self._cache[key] = (self.clock() + self.cache_ttl, answer)
        self._cache.move_to_end(key)
        if len(self._cache) > self.cache_size:
            self._cache.popitem(last=False)

    async def complete(
        self, tenant: str, request: CompletionRequest, *, use_cache: bool
    ) -> tuple[Answer, str]:
        metrics = self.metrics(tenant)
        key = None
        if use_cache and self.cache_size and request.temperature == 0:
            key = (tenant, sha256(request.model_dump_json().encode()).digest())
            cached = self._lookup(key)
            if cached is not None:
                metrics.cache_hits += 1
                return cached, "hit"

        if self._in_flight >= self.max_in_flight:
            raise GatewayBusy
        if key is not None:
            metrics.cache_misses += 1
        self._in_flight += 1
        try:
            answer = await self._complete_upstream(request, metrics)
        finally:
            self._in_flight -= 1

        if key is not None and answer.provider == self.providers[0].name:
            self._store(key, answer)
        return answer, "miss" if key is not None else "bypass"

    async def _complete_upstream(self, request: CompletionRequest, metrics: Metrics) -> Answer:
        for provider in self.providers:
            metrics.upstream_attempts += 1
            try:
                async with asyncio.timeout(self.provider_timeout):
                    result = await provider.complete(request)
            except asyncio.CancelledError:
                metrics.upstream_cancelled += 1
                raise
            except TimeoutError:
                metrics.upstream_failures += 1
                continue
            except ProviderFailure as error:
                metrics.upstream_failures += 1
                if not error.transient:
                    raise UpstreamRejected from None
                continue
            metrics.record_success(provider, result)
            return Answer(provider.name, provider.model, result)
        raise UpstreamUnavailable
