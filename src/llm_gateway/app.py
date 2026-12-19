import asyncio
import os
from collections.abc import AsyncIterator, Callable, Sequence
from contextlib import asynccontextmanager
from secrets import compare_digest
from time import monotonic, time
from typing import Annotated
from uuid import uuid4

import httpx
from fastapi import FastAPI, HTTPException, Request, Response, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import ValidationError
from starlette.requests import ClientDisconnect

from llm_gateway.config import TENANT_TOKEN, Settings, read_pricing
from llm_gateway.gateway import (
    Gateway,
    GatewayBusy,
    RateLimited,
    UpstreamRejected,
    UpstreamUnavailable,
)
from llm_gateway.models import (
    Choice,
    CompletionMessage,
    CompletionRequest,
    CompletionResponse,
    Message,
)
from llm_gateway.providers import PROVIDER_URLS, ChatProvider, FakeProvider, Provider

REQUEST_BYTES_LIMIT = 32 * 1024
BEARER = HTTPBearer(auto_error=False)
BearerCredential = Annotated[HTTPAuthorizationCredentials | None, Security(BEARER)]


def _tenant(credentials: BearerCredential, tenants: dict[str, str]) -> str:
    if credentials and TENANT_TOKEN.fullmatch(token := credentials.credentials):
        match = None
        for tenant, key in tenants.items():
            if compare_digest(token, key):
                match = tenant
        if match is not None:
            return match
    raise HTTPException(401, "authentication required", headers={"WWW-Authenticate": "Bearer"})


async def _body(request: Request, timeout: float) -> CompletionRequest:
    content_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    encoding = request.headers.get("content-encoding", "identity").strip().lower()
    if encoding != "identity":
        raise HTTPException(415, "request content encoding must be identity")
    if content_type != "application/json":
        raise HTTPException(415, "content type must be application/json")
    data = bytearray()
    try:
        async with asyncio.timeout(timeout):
            async for chunk in request.stream():
                if len(data) + len(chunk) > REQUEST_BYTES_LIMIT:
                    raise HTTPException(413, "request body is too large")
                data.extend(chunk)
    except TimeoutError:
        raise HTTPException(408, "request body timed out") from None
    except ClientDisconnect:
        raise HTTPException(400, "request body was interrupted") from None
    try:
        return CompletionRequest.model_validate_json(data)
    except (ValidationError, ValueError):
        raise HTTPException(422, "invalid chat completion request") from None


def _configured_providers(settings: Settings, client: httpx.AsyncClient) -> Sequence[Provider]:
    if settings.mode == "offline":
        return [FakeProvider("offline")]
    if settings.mode == "offline-fallback":
        return [
            FakeProvider("offline-primary", fail_transiently=True),
            FakeProvider("offline-backup"),
        ]

    providers = []
    for name in PROVIDER_URLS:
        prefix = name.upper()
        api_key = os.environ.get(f"{prefix}_API_KEY")
        model = os.environ.get(f"{prefix}_MODEL")
        if api_key and model:
            providers.append(ChatProvider(name, model, client, api_key, read_pricing(name)))
        elif api_key or model:
            raise ValueError(f"configure both {prefix}_API_KEY and {prefix}_MODEL")
    if not providers:
        raise ValueError("live mode requires at least one provider with credentials and a model")
    return providers


def create_app(
    settings: Settings | None = None,
    providers: Sequence[Provider] | None = None,
    *,
    clock: Callable[[], float] = monotonic,
) -> FastAPI:
    settings = settings or Settings.from_env()
    tenants = settings.tenants.copy()

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        async with httpx.AsyncClient(
            timeout=5, trust_env=False, headers={"Accept-Encoding": "identity"}
        ) as client:
            application.state.gateway = Gateway(
                providers if providers is not None else _configured_providers(settings, client),
                request_limit=settings.request_limit,
                cache_size=settings.cache_size,
                cache_ttl=settings.cache_ttl,
                max_in_flight=settings.max_in_flight,
                provider_timeout=settings.provider_timeout,
                clock=clock,
            )
            yield

    application = FastAPI(title="LLM Gateway Proxy", version="0.1.0", lifespan=lifespan)

    @application.get("/healthz", tags=["operations"])
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @application.get("/v1/metrics", tags=["operations"])
    async def metrics(
        request: Request, response: Response, credentials: BearerCredential
    ) -> dict[str, str | int | float | None]:
        tenant = _tenant(credentials, tenants)
        response.headers["Cache-Control"] = "no-store"
        return request.app.state.gateway.metrics(tenant).snapshot()

    request_schema = CompletionRequest.model_json_schema()
    request_schema["properties"]["messages"]["items"] = Message.model_json_schema()
    request_schema.pop("$defs")

    @application.post(
        "/v1/chat/completions",
        response_model=CompletionResponse,
        openapi_extra={
            "requestBody": {
                "required": True,
                "content": {"application/json": {"schema": request_schema}},
            }
        },
        tags=["chat"],
    )
    async def complete(
        request: Request, response: Response, credentials: BearerCredential
    ) -> CompletionResponse:
        tenant = _tenant(credentials, tenants)
        gateway: Gateway = request.app.state.gateway
        try:
            gateway.admit(tenant)
        except RateLimited as error:
            raise HTTPException(
                429, "tenant rate limit exceeded", headers={"Retry-After": str(error.retry_after)}
            ) from None

        payload = await _body(request, settings.body_timeout)
        use_cache = request.headers.get("x-use-cache", "").lower() == "true"
        try:
            answer, cache_status = await gateway.complete(tenant, payload, use_cache=use_cache)
        except (UpstreamUnavailable, GatewayBusy):
            raise HTTPException(503, "completion temporarily unavailable") from None
        except UpstreamRejected:
            raise HTTPException(502, "upstream provider rejected the completion") from None
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Gateway-Cache"] = cache_status
        response.headers["X-Gateway-Provider"] = answer.provider
        return CompletionResponse(
            id=f"chatcmpl-{uuid4().hex}",
            created=int(time()),
            model=answer.model,
            choices=[
                Choice(
                    message=CompletionMessage(content=answer.result.text),
                    finish_reason=answer.result.finish_reason,
                )
            ],
            usage=answer.result.usage,
        )

    return application
