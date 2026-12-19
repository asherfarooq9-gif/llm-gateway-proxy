# LLM Gateway Proxy

A FastAPI gateway for non-streaming chat completions. It enforces per-tenant request
limits, caches explicitly opted-in deterministic requests, and tries a second provider
after transient upstream failures. Each tenant can inspect its own usage and estimated
cost. The default mode uses a local fake and needs no provider credentials.

## Run the offline demo

Install Python 3.11+ and [uv](https://docs.astral.sh/uv/), then run:

```sh
uv sync --locked
export GATEWAY_TENANTS='{"demo":"local-demo-key-0001"}'
uv run --locked llm-gateway
```

In another terminal, send the same opt-in request twice. The response headers show
`x-gateway-cache: miss` and then `x-gateway-cache: hit`.

```sh
for attempt in 1 2; do
  curl --fail-with-body -si http://127.0.0.1:8712/v1/chat/completions \
    -H 'Authorization: Bearer local-demo-key-0001' \
    -H 'Content-Type: application/json' \
    -H 'X-Use-Cache: true' \
    -d '{"model":"default","messages":[{"role":"user","content":"Explain a message queue."}]}'
  printf '\n'
done
curl --fail-with-body -s http://127.0.0.1:8712/v1/metrics \
  -H 'Authorization: Bearer local-demo-key-0001'
```

Restart with `GATEWAY_MODE=offline-fallback` to simulate a transient primary failure.
The same request returns `x-gateway-provider: offline-backup`. The fake echoes the
last user message with an offline prefix and counts whitespace-delimited words for
usage. Both fake providers have zero cost.

Interactive API docs are available at `/docs`.

## Behavior

| Endpoint | Behavior |
| --- | --- |
| `GET /healthz` | Process liveness. It makes no upstream request. |
| `POST /v1/chat/completions` | Bearer-authenticated chat with one text choice. The model alias is `default`. |
| `GET /v1/metrics` | Bearer-authenticated JSON counters for the caller’s tenant. |

Each authenticated completion attempt consumes quota before body validation or
cache lookup. A full sliding 60-second window returns `429` with `Retry-After`.
The gateway limits completion requests to 32 KiB, gives each body five seconds
to arrive by default, and allows 1–16 messages and 1–1,024 requested output tokens.
It returns `408` for an incomplete body at the deadline and `415` for encoded
request bodies. It accepts text-only messages and forwards
their content without trimming. A separate concurrency cap limits upstream work.

The cache uses a tenant ID and a digest of the validated request, including
generation settings. Only requests with `X-Use-Cache: true` and temperature zero
can use it. Live models can still produce differing responses at temperature zero.
The bounded, in-memory cache uses a TTL and LRU eviction. It stores successful
primary answers so a fallback response cannot delay recovery of the primary.
Cached answers retain original token usage in the response. The metrics endpoint
counts provider-reported tokens and estimated cost only when a fresh upstream
completion succeeds.

A transient network failure, timeout, HTTP 408, HTTP 429, or HTTP 5xx can move
the request to the next provider. Each provider is attempted at most once. The
gateway returns `503` if it runs out of providers after transient failures or
reaches its in-flight limit, and `502` on permanent or invalid upstream responses.
Provider response bodies must use identity encoding and fit within 256 KiB.

## Configuration

| Variable | Default and meaning |
| --- | --- |
| `GATEWAY_TENANTS` | Required JSON object mapping up to 100 tenant names to unique bearer tokens. |
| `GATEWAY_MODE` | `offline`, `offline-fallback`, or `live`. |
| `GATEWAY_RATE_LIMIT` | `30` authenticated attempts per tenant per 60 seconds. |
| `GATEWAY_CACHE_SIZE` | `256` entries across tenants. Set to `0` to disable storage. |
| `GATEWAY_CACHE_TTL` | `300` seconds. |
| `GATEWAY_MAX_IN_FLIGHT` | `16` simultaneous upstream completion chains. |
| `GATEWAY_BODY_TIMEOUT` | `5` seconds to receive a body. Set an integer from 1 to 30. |

For live mode, set `GATEWAY_MODE=live` and supply a key and compatible model via
`OPENAI_API_KEY` and `OPENAI_MODEL` or via `GROQ_API_KEY` and `GROQ_MODEL`.
When both are configured, OpenAI is primary and Groq is backup. The adapters
use fixed provider endpoints, and the server selects the upstream model.
Choose chat-completions models that accept `temperature` and `max_tokens` and
return one text choice. Generate random tenant tokens and inject credentials
through your deployment's secret manager.

Optionally set both `<PROVIDER>_INPUT_USD_PER_MILLION` and
`<PROVIDER>_OUTPUT_USD_PER_MILLION` for each configured model. The gateway
multiplies each usage count by its configured input or output price and divides
by one million. Missing pricing or usage increments `unpriced_successes`.
The estimate omits provider charges for failed or cancelled attempts, cached
tokens billed at a discount, and provider-specific fees. Reconcile with provider
invoices for billing. Offline tests exercise the adapters through an HTTP mock.
Live calls can send request text to either configured provider.

## Deploy behind an ingress

With the environment configured, point your reverse proxy or service supervisor at
`uv run --locked llm-gateway --host 127.0.0.1 --port 8712`. If the ingress runs in
a different container, bind to the service interface and allow access only from
that ingress. Configure HTTPS, request-header and body deadlines, connection
limits, and a 32 KiB request body limit at the ingress. Use `GET /healthz` for
liveness. That endpoint does not verify provider connectivity or authorization.

The launcher uses one Uvicorn worker even if `WEB_CONCURRENCY` is set. It sets
a 128-connection/task limit, a five-second keep-alive timeout, and a 25-second
graceful shutdown deadline. It ignores forwarded headers and disables Uvicorn
access logs. Use redacted ingress logs for operational monitoring. During shutdown,
drain ingress traffic and allow enough time for the launcher to finish or cancel
the remaining work.

Run a single replica. Starting a second replica or using a multi-worker ASGI
launch creates independent rate quotas, cache contents, and counters. Restarts
reset all three. Cache TTL limits reuse. Expired entries can remain in process
memory until lookup, eviction, or restart. Leave cache opt-in disabled for
requests whose responses should never be kept in memory after completion.

See [interview notes](docs/interview-notes.md) for design tradeoffs and a
multi-worker rollout plan.

## Verify

```sh
uv run --locked pytest -q
uv run --locked ruff check .
uv run --locked ruff format --check .
uv run --locked bandit -r src
```

The gateway supports text chat completions. Streaming, tool calls, and billing
settlement are outside its scope. See the [recorded checks](docs/verification.md).

See the [local verification report](docs/verification.md) for the recorded checks.
