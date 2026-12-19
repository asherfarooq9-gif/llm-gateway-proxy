# Interview notes

## Walk through one request

1. Resolve the bearer token to a configured tenant. Admit the request against the
   tenant’s sliding window before decoding the bounded JSON body.
2. Validate the model alias, messages, and generation settings. Check the tenant’s
   cache if the request opted in and its temperature is zero.
3. If upstream work is required, take one in-flight slot and attempt providers in
   priority order. The timeout applies per provider. A permanent upstream failure
   ends the chain.
4. Record token counts reported by a successful provider and estimate cost using
   explicitly configured prices. Cache only the primary provider’s eligible answer.
5. Return the normalized completion, provider and cache headers, and a fresh
   response ID.

## Design decisions

- **Sliding window.** A capped deque per tenant gives exact expiry semantics
  without storing unbounded request history. The rate guard runs before parsing and
  cache access so repeated cached or malformed traffic still consumes request quota.
- **Cache scope.** Tenant ID isolates cache keys. The key includes the validated
  generation options because two requests can share text and have different
  behavior. Opt-in gives callers control over retaining model output in memory.
- **Cost vs. response usage.** Cached responses retain generation token metadata,
  while the ledger only adds provider-reported usage from new successful calls.
  Missing usage or price information stays visible as an unpriced success.
- **Provider boundaries.** A small provider protocol keeps the routing logic
  independent of credentials and wire format. Offline tests simulate provider
  timeouts, permanent failure, transient failure, and valid HTTP responses.
- **Fallback.** A timeout can occur after an upstream provider has accepted and
  billed a request. A fallback can create another charge. Metrics make attempts,
  failures, and cancellations visible, but only provider billing data can resolve
  uncertain charges.

## Deployment tradeoffs

- The implementation uses one event loop and in-process state. A multi-worker
  rollout needs shared atomic quota updates, TTL cache storage with tenant-aware
  quotas, and a durable usage event sink. Canary with one tenant and compare
  provider-side token totals to the gateway ledger.
- In production, add ingress request deadlines, per-tenant upstream concurrency
  limits, circuit breakers for failing providers, and tenant-specific provider
  allowlists where contracts restrict data transfer. Currently the in-flight cap
  is global and one busy tenant can consume its capacity.
- Concurrent identical misses can produce separate upstream calls. Evaluate
  request coalescing if a load test shows repeated bursts for identical prompts.
- Evaluate cache hit rate among eligible requests, upstream error rates by
  provider, fallback counts, and response time percentiles. Measure these against
  representative traffic before making performance or savings claims.

## Portfolio description

Built a FastAPI chat-completion gateway with tenant-scoped quotas, TTL/LRU caching,
transient provider failover, and token-based cost estimates. Verified isolation and
failure paths with deterministic providers and an HTTP transport mock.
