from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import SecretStr

from sidecar.config import Settings, get_settings


def test_healthz_always_ok(client: TestClient) -> None:
    r = client.get("/healthz")
    assert r.status_code == 200
    assert r.json() == {"status": "ok", "detail": None}


def test_readyz_503_when_binary_missing(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("sidecar.routes.health._binary_ready", lambda: False)
    monkeypatch.setattr("sidecar.routes.health._identity_ready", lambda s: True)
    r = client.get("/readyz")
    assert r.status_code == 503
    assert "claude CLI" in r.json()["detail"]


def test_readyz_503_when_identity_missing(
    client: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("sidecar.routes.health._binary_ready", lambda: True)
    monkeypatch.setattr("sidecar.routes.health._identity_ready", lambda s: False)
    r = client.get("/readyz")
    assert r.status_code == 503
    assert "anthropic API key" in r.json()["detail"]


def test_readyz_200_when_all_good(client: TestClient, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sidecar.routes.health._binary_ready", lambda: True)
    monkeypatch.setattr("sidecar.routes.health._identity_ready", lambda s: True)
    r = client.get("/readyz")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


def _clear_identity_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
        monkeypatch.delenv(name, raising=False)


def test_identity_ready_with_settings_key(monkeypatch: pytest.MonkeyPatch) -> None:
    _clear_identity_env(monkeypatch)

    from sidecar.routes.health import _identity_ready

    s = Settings(bearer_secret=SecretStr("x"), anthropic_api_key=SecretStr("sk-test"))
    assert _identity_ready(s) is True


@pytest.mark.parametrize("name", ["ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"])
def test_identity_ready_with_env_credential(monkeypatch: pytest.MonkeyPatch, name: str) -> None:
    _clear_identity_env(monkeypatch)
    monkeypatch.setenv(name, "sk-test")

    from sidecar.routes.health import _identity_ready

    s = Settings(bearer_secret=SecretStr("x"), anthropic_api_key=None)
    assert _identity_ready(s) is True


def test_a_credential_withheld_from_the_cli_does_not_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # CODEX_ENV_PASSTHROUGH names are blanked in the claude CLI's env: turns would fail.
    _clear_identity_env(monkeypatch)
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "gateway-token")

    from sidecar.routes.health import _identity_ready

    s = Settings(bearer_secret=SecretStr("x"), codex_env_passthrough="ANTHROPIC_AUTH_TOKEN")
    assert _identity_ready(s) is False


def test_subscription_logins_do_not_count(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    # A subscription token, or a CLI login next to .claude.json: turns refuse to run on them.
    _clear_identity_env(monkeypatch)
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "oauth-token")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    (tmp_path / ".claude.json").write_text("{}")
    (tmp_path / ".credentials.json").write_text("{}")

    from sidecar.routes.health import _identity_ready

    s = Settings(bearer_secret=SecretStr("x"), anthropic_api_key=None)
    assert _identity_ready(s) is False


# What `codex login --with-api-key` / a ChatGPT `codex login` write (codex 0.172).
_API_KEY_AUTH = '{"auth_mode": "apikey", "OPENAI_API_KEY": "sk-test"}'
_CHATGPT_AUTH = '{"auth_mode": "chatgpt", "OPENAI_API_KEY": null, "tokens": {"access_token": "t"}}'


def _codex_settings(codex_env_passthrough: str = "") -> Settings:
    return Settings(
        bearer_secret=SecretStr("x"), provider="codex", codex_env_passthrough=codex_env_passthrough
    )


@pytest.fixture
def codex_home(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """An empty CODEX_HOME: its auth.json is the one file codex reads and writes."""
    home = tmp_path / "codex-home"
    home.mkdir()
    monkeypatch.setenv("CODEX_HOME", str(home))
    return home


def _use_codex_settings(app: FastAPI) -> None:
    # Settings reach the route through Depends(get_settings): override the dependency
    # with a parameterless callable (FastAPI reads the signature of an override).
    def codex_settings() -> Settings:
        return _codex_settings()

    app.dependency_overrides[get_settings] = codex_settings


def test_readyz_codex_503_when_binary_missing(
    client: TestClient, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use_codex_settings(app)
    monkeypatch.setattr("sidecar.routes.health._codex_binary_ready", lambda: False)
    monkeypatch.setattr("sidecar.routes.health._codex_identity_ready", lambda s: True)
    r = client.get("/readyz")
    assert r.status_code == 503
    assert "codex binary" in r.json()["detail"]


def test_readyz_codex_503_when_identity_missing(
    client: TestClient, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use_codex_settings(app)
    monkeypatch.setattr("sidecar.routes.health._codex_binary_ready", lambda: True)
    monkeypatch.setattr("sidecar.routes.health._codex_identity_ready", lambda s: False)
    r = client.get("/readyz")
    assert r.status_code == 503
    assert "codex API key" in r.json()["detail"]


def test_readyz_codex_200_when_all_good(
    client: TestClient, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    _use_codex_settings(app)
    monkeypatch.setattr("sidecar.routes.health._codex_binary_ready", lambda: True)
    monkeypatch.setattr("sidecar.routes.health._codex_identity_ready", lambda s: True)
    r = client.get("/readyz")
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


def test_codex_api_key_alone_is_not_ready_until_auth_json_exists(
    monkeypatch: pytest.MonkeyPatch, codex_home: Path
) -> None:
    # codex's env is allowlisted: the key only works once startup materialized auth.json.
    from sidecar.routes.health import _codex_identity_ready

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    assert _codex_identity_ready(_codex_settings()) is False


def test_codex_auth_file_follows_codex_home(
    monkeypatch: pytest.MonkeyPatch, codex_home: Path, tmp_path: Path
) -> None:
    from sidecar.routes.health import _codex_identity_ready

    monkeypatch.delenv("CODEX_API_KEY", raising=False)
    monkeypatch.setenv("CODEX_AUTH_PATH", str(tmp_path / "elsewhere.json"))  # ignored now
    (tmp_path / "elsewhere.json").write_text(_API_KEY_AUTH)
    s = _codex_settings()
    assert _codex_identity_ready(s) is False

    (codex_home / "auth.json").write_text(_API_KEY_AUTH)
    assert _codex_identity_ready(s) is True


def test_codex_env_credential_counts_when_passed_through(
    monkeypatch: pytest.MonkeyPatch, codex_home: Path
) -> None:
    from sidecar.routes.health import _codex_identity_ready

    monkeypatch.setenv("CODEX_API_KEY", "ck-test")
    s = _codex_settings(codex_env_passthrough="CODEX_API_KEY")
    assert _codex_identity_ready(s) is True


def test_codex_identity_ready_with_auth_file(
    monkeypatch: pytest.MonkeyPatch, codex_home: Path
) -> None:
    from sidecar.routes.health import _codex_identity_ready

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    (codex_home / "auth.json").write_text(_API_KEY_AUTH)
    assert _codex_identity_ready(_codex_settings()) is True


@pytest.mark.parametrize(
    "content",
    [
        _CHATGPT_AUTH,
        '{"OPENAI_API_KEY": null, "tokens": {"access_token": "t"}}',  # no auth_mode
        '{"auth_mode": "apikey"}',  # codex refuses it: "API key auth is missing a key"
        "not json",
    ],
)
def test_codex_chatgpt_login_is_not_ready(
    monkeypatch: pytest.MonkeyPatch, codex_home: Path, content: str
) -> None:
    # Turns refuse anything but an API key, even with a passed-through env credential.
    from sidecar.routes.health import _codex_identity_ready

    monkeypatch.setenv("CODEX_API_KEY", "ck-test")
    (codex_home / "auth.json").write_text(content)
    s = _codex_settings(codex_env_passthrough="CODEX_API_KEY")
    assert _codex_identity_ready(s) is False


def test_codex_identity_ready_with_nothing(
    monkeypatch: pytest.MonkeyPatch, codex_home: Path
) -> None:
    from sidecar.routes.health import _codex_identity_ready

    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    assert _codex_identity_ready(_codex_settings()) is False


def test_claude_cli_resolves_the_sdk_bundled_binary_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The SDK runs its bundled CLI even when another `claude` is on PATH (or none is).
    from sidecar.routes.health import _claude_cli_path

    monkeypatch.setenv("PATH", "")
    path = _claude_cli_path()

    assert path is not None
    assert path.endswith("_bundled/claude")
