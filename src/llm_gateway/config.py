import json
import os
import re
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

from llm_gateway.providers import Pricing

TENANT_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")
TENANT_TOKEN = re.compile(r"[A-Za-z0-9_.~-]{16,256}")


@dataclass(frozen=True)
class Settings:
    tenants: dict[str, str] = field(repr=False)
    request_limit: int = 30
    cache_size: int = 256
    cache_ttl: int = 300
    max_in_flight: int = 16
    provider_timeout: float = 10
    mode: str = "offline"
    body_timeout: float = 5

    def __post_init__(self) -> None:
        if not 1 <= len(self.tenants) <= 100:
            raise ValueError("configure between one and 100 tenants")
        for tenant, key in self.tenants.items():
            if not isinstance(tenant, str) or not TENANT_NAME.fullmatch(tenant):
                raise ValueError("invalid tenant name")
            if not isinstance(key, str) or not TENANT_TOKEN.fullmatch(key):
                raise ValueError("tenant tokens must be 16–256 URL-safe ASCII characters")
        if len(set(self.tenants.values())) != len(self.tenants):
            raise ValueError("tenant tokens must be unique")
        if not 1 <= self.request_limit <= 10_000:
            raise ValueError("request_limit must be between 1 and 10,000")
        if not 0 <= self.cache_size <= 1024:
            raise ValueError("cache_size must be between 0 and 1024")
        if not 1 <= self.cache_ttl <= 3600:
            raise ValueError("cache_ttl must be between 1 and 3,600 seconds")
        if not 1 <= self.max_in_flight <= 128:
            raise ValueError("max_in_flight must be between 1 and 128")
        if not 0.01 <= self.provider_timeout <= 60:
            raise ValueError("provider_timeout must be between 0.01 and 60 seconds")
        if not 0.01 <= self.body_timeout <= 30:
            raise ValueError("body_timeout must be between 0.01 and 30 seconds")
        if self.mode not in {"offline", "offline-fallback", "live"}:
            raise ValueError("GATEWAY_MODE must be offline, offline-fallback, or live")

    @classmethod
    def from_env(cls) -> "Settings":
        raw_tenants = os.environ.get("GATEWAY_TENANTS")
        if raw_tenants is None:
            raise ValueError("set GATEWAY_TENANTS to a JSON object mapping tenant names to tokens")
        try:
            tenants = json.loads(raw_tenants)
        except (ValueError, RecursionError):
            raise ValueError("GATEWAY_TENANTS must be a valid JSON object") from None
        if not isinstance(tenants, dict):
            raise ValueError("GATEWAY_TENANTS must be a JSON object")
        return cls(
            tenants=tenants,
            request_limit=_integer("GATEWAY_RATE_LIMIT", 30),
            cache_size=_integer("GATEWAY_CACHE_SIZE", 256),
            cache_ttl=_integer("GATEWAY_CACHE_TTL", 300),
            max_in_flight=_integer("GATEWAY_MAX_IN_FLIGHT", 16),
            body_timeout=_integer("GATEWAY_BODY_TIMEOUT", 5),
            mode=os.environ.get("GATEWAY_MODE", "offline"),
        )


def _integer(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, str(default)))
    except ValueError:
        raise ValueError(f"{name} must be an integer") from None


def read_pricing(provider: str) -> Pricing | None:
    prefix = provider.upper()
    input_price = os.environ.get(f"{prefix}_INPUT_USD_PER_MILLION")
    output_price = os.environ.get(f"{prefix}_OUTPUT_USD_PER_MILLION")
    if input_price is None and output_price is None:
        return None
    if input_price is None or output_price is None:
        raise ValueError(f"configure both {prefix} price variables or omit both")
    try:
        return Pricing(Decimal(input_price), Decimal(output_price))
    except (InvalidOperation, ValueError):
        raise ValueError(f"invalid {prefix} price configuration") from None
