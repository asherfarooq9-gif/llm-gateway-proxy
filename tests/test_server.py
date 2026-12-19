import sys

import pytest
import uvicorn

from llm_gateway.server import main


def test_launcher_pins_single_worker_and_applies_server_limits(monkeypatch: pytest.MonkeyPatch):
    def run(app: str, **options: object) -> None:
        assert app == "llm_gateway.app:create_app"
        assert options["factory"] is True
        assert options["workers"] == 1
        assert options["host"] == "127.0.0.1"
        assert options["port"] == 9012
        assert options["limit_concurrency"] == 128
        assert options["timeout_keep_alive"] == 5
        assert options["timeout_graceful_shutdown"] == 25
        assert options["reload"] is False
        assert options["proxy_headers"] is False
        assert options["access_log"] is False

    monkeypatch.setenv("WEB_CONCURRENCY", "3")
    monkeypatch.setattr(sys, "argv", ["llm-gateway", "--port", "9012"])
    monkeypatch.setattr(uvicorn, "run", run)

    main()
