import json
from collections.abc import Iterator
from pathlib import Path
from typing import NoReturn

import pytest
from fastapi.testclient import TestClient

from sidecar.config import Settings


def test_startup_creates_cli_state_dirs_hidden_by_a_volume(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    # A volume mounted over the image's state dir starts empty; codex refuses a
    # CODEX_HOME that does not exist, so startup must create it.
    from sidecar.app import create_app

    codex_home = tmp_path / "state" / "codex"
    claude_dir = tmp_path / "state" / "claude"
    monkeypatch.setenv("CODEX_HOME", str(codex_home))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude_dir))

    with TestClient(create_app()):
        pass

    assert codex_home.is_dir()
    assert claude_dir.is_dir()


def test_codex_warns_that_static_mcp_servers_are_ignored(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # MCP_CONFIG_PATH servers are claude-only; codex reads its own config.toml.
    from sidecar.app import create_app
    from sidecar.config import get_settings

    static = tmp_path / "mcp.json"
    static.write_text('{"mcpServers": {"docs": {"type": "http", "url": "http://x/mcp"}}}')
    monkeypatch.setenv("PROVIDER", "codex")
    monkeypatch.setenv("MCP_CONFIG_PATH", str(static))
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "codex"))
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    get_settings.cache_clear()
    try:
        with TestClient(create_app()):
            pass
    finally:
        get_settings.cache_clear()

    assert '"mcp.static_config_ignored"' in capsys.readouterr().out


def test_router_errors_have_the_error_schema_shape(client: TestClient) -> None:
    # Unknown path and wrong method are raised by Starlette's router, outside any route.
    r = client.get("/no/such/path")
    assert r.status_code == 404
    assert r.json() == {"code": "not_found", "message": "Not Found"}

    r = client.get("/v1/converse")
    assert r.status_code == 405
    assert r.json() == {"code": "bad_request", "message": "Method Not Allowed"}
    assert "POST" in r.headers["allow"]


def test_an_unhandled_exception_is_a_json_500_without_the_exception_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from sidecar.app import create_app
    from sidecar.routes import health

    def boom(_settings: Settings) -> NoReturn:
        raise RuntimeError("private detail sk-proj-abcdef123456")

    monkeypatch.setattr(health, "_readyz_checks", boom)
    with TestClient(create_app(), raise_server_exceptions=False) as client:
        r = client.get("/readyz")

    assert r.status_code == 500
    assert r.json() == {"code": "internal", "message": "internal error"}


def _oversized_json() -> bytes:
    from sidecar.models import MAX_REQUEST_BODY_BYTES

    filler = b"a" * MAX_REQUEST_BODY_BYTES
    return b'{"sessionKey": "k", "prompt": "' + filler + b'"}'


def test_a_body_announced_too_large_is_refused_before_auth_unread(client: TestClient) -> None:
    # FastAPI reads a body whole before any dependency (the bearer check) runs: without a
    # limit an unauthenticated caller could make the sidecar buffer any size.
    r = client.post(
        "/v1/converse", content=_oversized_json(), headers={"Content-Type": "application/json"}
    )

    assert r.status_code == 413
    assert r.json() == {"code": "bad_request", "message": "Content Too Large"}


def test_a_chunked_body_that_runs_over_the_limit_is_refused_before_auth(
    client: TestClient,
) -> None:
    body = _oversized_json()

    def chunks() -> Iterator[bytes]:  # no Content-Length: the limit counts what arrives
        for start in range(0, len(body), 1 << 20):
            yield body[start : start + (1 << 20)]

    r = client.post("/v1/converse", content=chunks(), headers={"Content-Type": "application/json"})

    assert r.status_code == 413
    assert r.json() == {"code": "bad_request", "message": "Content Too Large"}


def test_the_largest_valid_prompt_fits_the_body_limit(client: TestClient) -> None:
    # 1,000,000 astral characters, JSON-escaped as surrogate pairs (12 bytes each).
    body = json.dumps({"sessionKey": "k", "prompt": "\U0001f600" * 1_000_000}).encode()

    r = client.post("/v1/converse", content=body, headers={"Content-Type": "application/json"})

    assert r.status_code == 401  # past the limit; stopped by the bearer check
