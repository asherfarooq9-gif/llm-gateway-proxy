# Verification

Local verification recorded on 2026-12-19 UTC.

The dependency audit checks the locked runtime dependencies against PyPI advisory data.

## Locked environment

Command `uv sync --locked`.

Exit status `0`.

```text
Resolved 32 packages in 1ms
Checked 31 packages in 0.52ms
```

## Tests

Command `uv run --locked pytest -q`.

Exit status `0`.

```text
..........................                                               [100%]
26 passed in 1.34s
```

## Lint

Command `uv run --locked ruff check .`.

Exit status `0`.

```text
All checks passed!
```

## Formatting

Command `uv run --locked ruff format --check .`.

Exit status `0`.

```text
13 files already formatted
```

## Static security scan

Command `uv run --locked bandit -r src`.

Exit status `0`.

```text
[main]	INFO	profile include tests: None
[main]	INFO	profile exclude tests: None
[main]	INFO	cli include tests: None
[main]	INFO	cli exclude tests: None
[main]	INFO	running on Python 3.12.14
Run started:2026-12-19 19:41:40.031452+00:00

Test results:
	No issues identified.

Code scanned:
	Total lines of code: 579
	Total lines skipped (#nosec): 0
	Total potential issues skipped due to specifically being disabled (e.g., #nosec BXXX): 0

Run metrics:
	Total issues (by severity):
		Undefined: 0
		Low: 0
		Medium: 0
		High: 0
	Total issues (by confidence):
		Undefined: 0
		Low: 0
		Medium: 0
		High: 0
Files skipped (0):
```

## Runtime dependency audit

Command `uvx --from pip-audit==2.10.0 pip-audit --disable-pip --require-hashes --strict --progress-spinner off -r runtime.txt`.

Exit status `0`.

```text
No known vulnerabilities found
```

## HTTP launcher smoke test

Started the offline server with `WEB_CONCURRENCY=3` and `GATEWAY_RATE_LIMIT=2`.
A local HTTP client checked health, made three matching chat requests, and read
the tenant counters. The startup log reported one server process.

```text
Health ok. Chat HTTP statuses: 200, 200, 429. Cache: miss, hit. Upstream attempts: 1.
Server processes started despite WEB_CONCURRENCY=3: 1
```
