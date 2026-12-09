"""The CLI flags the real SDK passes for the sidecar's agent policy."""

import json
from pathlib import Path

import pytest

from .harness import SidecarServer, StartSidecar, converse, precondition

pytestmark = pytest.mark.integration


def _cli_argv(srv: SidecarServer) -> list[str]:
    [line] = [msg for _pid, msg in srv.fake_log_lines() if msg.startswith("start")]
    argv: list[str] = json.loads(line.split(" argv=", 1)[1])
    return argv


def _option_values(argv: list[str], flag: str) -> list[str]:
    """Every value `flag` is given, as `--flag value` or `--flag=value`: the SDK sends
    either form (one argument from 0.2.190 on, so a value cannot pass for an option)."""
    values = [arg.removeprefix(f"{flag}=") for arg in argv if arg.startswith(f"{flag}=")]
    values += [argv[i + 1] for i, arg in enumerate(argv[:-1]) if arg == flag]
    return values


def test_default_policy_reaches_the_cli(start_sidecar: StartSidecar, tmp_path: Path) -> None:
    static = tmp_path / "mcp.json"
    static.write_text(json.dumps({"mcpServers": {"domain-tools": {"type": "http", "url": "u"}}}))
    srv = start_sidecar(mode="normal", MCP_CONFIG_PATH=str(static))

    r = converse(srv.port, "k-policy")
    precondition(r.event_names == ["session", "text", "done"], f"turn failed: {r.events}")
    argv = _cli_argv(srv)

    assert _option_values(argv, "--permission-mode") == ["dontAsk"]
    assert _option_values(argv, "--setting-sources") == [""]  # no user/project/local settings
    assert "--strict-mcp-config" in argv
    [allowed] = _option_values(argv, "--allowedTools")
    assert "mcp__domain-tools" in allowed.split(",")
    assert _option_values(argv, "--tools") == []  # CLI default toolset unless CLAUDE_TOOLS is set


def test_claude_tools_empty_disables_built_ins(start_sidecar: StartSidecar) -> None:
    srv = start_sidecar(mode="normal", CLAUDE_TOOLS="")

    r = converse(srv.port, "k-no-tools")
    precondition(r.event_names == ["session", "text", "done"], f"turn failed: {r.events}")
    argv = _cli_argv(srv)

    assert _option_values(argv, "--tools") == [""]


def test_claude_restricted_reaches_the_cli(start_sidecar: StartSidecar) -> None:
    srv = start_sidecar(mode="normal", CLAUDE_RESTRICTED="true")

    r = converse(srv.port, "k-restricted")
    precondition(r.event_names == ["session", "text", "done"], f"turn failed: {r.events}")

    assert "--restricted" in _cli_argv(srv)
