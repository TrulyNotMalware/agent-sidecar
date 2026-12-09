import pytest
from pydantic import ValidationError

from sidecar.config import Settings


def _settings(**overrides: object) -> Settings:
    # Raw env-style values (plain str for a SecretStr, unknown literals) are what these
    # tests feed through pydantic-settings' validation, so they are untyped on purpose.
    return Settings(_env_file=None, **overrides)  # type: ignore[arg-type]  # raw values under test


def test_missing_bearer_secret_fails_at_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("BEARER_SECRET", raising=False)

    with pytest.raises(ValidationError, match="bearer_secret"):
        Settings(_env_file=None)


def test_empty_bearer_secret_fails_at_startup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BEARER_SECRET", "")

    with pytest.raises(ValidationError, match="bearer_secret"):
        Settings(_env_file=None)


def test_bearer_secret_is_not_exposed_in_repr() -> None:
    s = _settings(bearer_secret="super-secret-value")

    assert "super-secret-value" not in repr(s)
    assert s.bearer_secret.get_secret_value() == "super-secret-value"


def test_codex_defaults_to_read_only_sandbox_and_parses_passthrough() -> None:
    s = _settings(bearer_secret="x", codex_env_passthrough=" AZURE_KEY, ,FOO ")

    assert s.codex_sandbox == "read-only"
    assert s.codex_env_passthrough_names == ("AZURE_KEY", "FOO")


def test_codex_sandbox_rejects_unknown_modes() -> None:
    with pytest.raises(ValidationError):
        _settings(bearer_secret="x", codex_sandbox="yolo")


def test_shutdown_grace_must_leave_room_for_a_frame() -> None:
    with pytest.raises(ValidationError):
        _settings(bearer_secret="x", shutdown_grace_sec=0)


def test_bearer_secret_trailing_newline_is_stripped() -> None:
    s = _settings(bearer_secret="from-a-k8s-secret\n")
    assert s.bearer_secret.get_secret_value() == "from-a-k8s-secret"


def test_whitespace_only_bearer_secret_is_rejected() -> None:
    with pytest.raises(ValidationError):
        _settings(bearer_secret=" \n ")


def test_anthropic_api_key_is_not_exposed_in_repr() -> None:
    s = _settings(bearer_secret="x", anthropic_api_key="sk-ant-secret")
    assert "sk-ant-secret" not in repr(s)


def test_allowed_tool_rules_keep_commas_inside_parentheses() -> None:
    s = _settings(
        bearer_secret="x",
        claude_allowed_tools="Bash(git log --format=a,b:*), Read ,WebFetch",
        claude_disallowed_tools="mcp__domain-tools__delete_all",
    )

    assert s.claude_allowed_tools_names == ("Bash(git log --format=a,b:*)", "Read", "WebFetch")
    assert s.claude_disallowed_tools_names == ("mcp__domain-tools__delete_all",)


def test_unknown_setting_source_fails_at_startup() -> None:
    with pytest.raises(ValidationError, match="bogus"):
        _settings(bearer_secret="x", claude_setting_sources="user,bogus")


@pytest.mark.parametrize("given", ["info", "Info", "INFO"])
def test_log_level_is_case_insensitive(given: str) -> None:
    assert _settings(bearer_secret="x", log_level=given).log_level == "INFO"


def test_unknown_log_level_fails_at_startup() -> None:
    with pytest.raises(ValidationError):
        _settings(bearer_secret="x", log_level="verbose")


def test_mcp_server_name_default_is_neutral_and_validated() -> None:
    assert _settings(bearer_secret="x").mcp_server_name == "domain-tools"
    with pytest.raises(ValidationError):
        _settings(bearer_secret="x", mcp_server_name="a.b")  # TOML key path


@pytest.mark.parametrize(
    "overrides",
    [
        {"max_concurrent": 0},  # every request would be `busy`
        {"turn_timeout_sec": 0},  # every turn an immediate `timeout`
        {"max_turns": 0},
        {"max_budget_usd": 0},
        {"max_budget_usd": "inf"},
    ],
)
def test_limits_must_be_positive_and_finite(overrides: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        _settings(bearer_secret="x", **overrides)


def test_allowed_models_are_a_comma_list() -> None:
    s = _settings(bearer_secret="x", allowed_models=" claude-a, ,claude-b ")

    assert s.allowed_models_names == ("claude-a", "claude-b")
    assert _settings(bearer_secret="x").allowed_models_names == ()


@pytest.mark.parametrize("blank", ["", "  "])
def test_blank_optional_paths_and_url_mean_unset(blank: str) -> None:
    # The image presets CLAUDE_MD_PATH and MCP_CONFIG_PATH; a k8s env entry can blank
    # them but not unset them. Blank used to be Path(".") — the cwd, a directory: every
    # turn then failed reading it as the base system prompt or passing it as mcp.json.
    s = _settings(
        bearer_secret="x", claude_md_path=blank, mcp_config_path=blank, mcp_server_url=blank
    )

    assert s.claude_md_path is None
    assert s.mcp_config_path is None
    assert s.mcp_server_url is None
