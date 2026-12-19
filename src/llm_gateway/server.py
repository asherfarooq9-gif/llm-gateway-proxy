"""Single-process Uvicorn entry point for the gateway's in-memory state."""

import argparse

import uvicorn


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1", help="bind interface")
    parser.add_argument("--port", default=8712, type=int, help="bind port")
    args = parser.parse_args()
    uvicorn.run(
        "llm_gateway.app:create_app",
        factory=True,
        host=args.host,
        port=args.port,
        workers=1,
        reload=False,
        limit_concurrency=128,
        timeout_keep_alive=5,
        timeout_graceful_shutdown=25,
        proxy_headers=False,
        access_log=False,
    )
