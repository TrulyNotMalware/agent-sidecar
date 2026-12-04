"""The real CLIs — claude: the SDK's bundled binary; codex: `codex` on PATH — against
fake model APIs and a fake MCP server. No credentials, no quota.

What the fake-CLI tests cannot show: that the real CLIs accept the flags and config
the runners pass, what their event streams actually look like, and that the per-turn
MCP server is reached with the turn token.
"""

import json
import os
import shutil
import socket
import subprocess
import sys
import urllib.request
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Protocol, TypedDict

import pytest

from sidecar.codex_runner import codex_api_key_auth

from .harness import (
    HERE,
    SidecarServer,
    StartSidecar,
    StreamResult,
    converse,
    precondition,
    wait_until,
)

pytestmark = pytest.mark.integration

TURN_TOKEN = "turn-token-for-the-mcp-server"
SYSTEM_MARK = "SYSTEM-PROMPT-MARKER"


class FakeServers(TypedDict):
    """What one call of the fakes fixture started."""

    api: str  # base URL of the fake model API
    mcp: str  # URL of the fake MCP server
    record: Path  # one NN.json per main-loop request the model API received
    auth_log: Path  # the Authorization header of every MCP request


class StartFakes(Protocol):
    """The fakes fixture: start the fake `kind` model API and the fake MCP server."""

    def __call__(self, kind: str, **env: str) -> FakeServers: ...


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port: int = s.getsockname()[1]
        return port


def _serve(
    args: list[str], port: int, log: Path, env: dict[str, str] | None = None
) -> subprocess.Popen[bytes]:
    with log.open("wb") as out:
        proc = subprocess.Popen(
            [sys.executable, *args],
            stdout=out,
            stderr=subprocess.STDOUT,
            env={**os.environ, **(env or {})},
        )

    def _up() -> bool:
        try:
            urllib.request.build_opener(urllib.request.ProxyHandler({})).open(
                f"http://127.0.0.1:{port}/", timeout=0.5
            )
        except urllib.error.HTTPError:
            return True  # any HTTP answer means it is listening
        except OSError:
            return proc.poll() is not None
        return True

    if not wait_until(_up, timeout=15) or proc.poll() is not None:
        pytest.fail(f"harness: {args[0]} did not start:\n{log.read_text()}")
    return proc


@pytest.fixture
def fakes(tmp_path: Path) -> Iterator[StartFakes]:
    procs: list[subprocess.Popen[bytes]] = []

    def start(kind: str, **env: str) -> FakeServers:
        api_port, mcp_port = _free_port(), _free_port()
        record = tmp_path / f"{kind}-requests"
        auth_log = tmp_path / "mcp-auth.log"
        auth_log.touch()
        procs.append(
            _serve(
                [str(HERE / "fake_model_apis.py"), kind, str(api_port), str(record)],
                api_port,
                tmp_path / f"{kind}-api.log",
                env,
            )
        )
        procs.append(
            _serve(
                [str(HERE / "fake_mcp_server.py"), str(mcp_port), str(auth_log)],
                mcp_port,
                tmp_path / "mcp.log",
            )
        )
        return {
            "api": f"http://127.0.0.1:{api_port}",
            "mcp": f"http://127.0.0.1:{mcp_port}/mcp",
            "record": record,
            "auth_log": auth_log,
        }

    yield start
    for p in procs:
        p.kill()
        p.wait()


def _requests(record: Path) -> list[dict[str, Any]]:
    return [json.loads(p.read_text()) for p in sorted(record.glob("*.json"))]


def _auth_headers(record: Path) -> list[dict[str, str | None]]:
    """The credential headers of the agent loop's requests, in order."""
    return [json.loads(p.read_text()) for p in sorted(record.glob("*.auth"))]


def _claude(
    start_sidecar: StartSidecar,
    fakes: StartFakes,
    sidecar_env: dict[str, str] | None = None,
    **env: str,
) -> tuple[SidecarServer, FakeServers]:
    f = fakes("anthropic", **env)
    srv = start_sidecar(
        real_cli=True,
        ANTHROPIC_BASE_URL=f["api"],
        ANTHROPIC_API_KEY="sk-ant-fake-integration-key",
        CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC="1",
        # The fake API does not play tool search (ToolSearch, then the deferred tool),
        # which the CLI turns on behind a custom ANTHROPIC_BASE_URL since 2.1.304: load
        # the MCP tools upfront, so the first request offers the echo tool.
        ENABLE_TOOL_SEARCH="false",
        MCP_SERVER_URL=f["mcp"],
        **(sidecar_env or {}),
    )
    return srv, f


def test_claude_settings_cannot_bring_back_a_subscription_login(
    start_sidecar: StartSidecar, fakes: StartFakes, tmp_path: Path
) -> None:
    # Loaded settings apply their `env` over the CLI's environment: one that blanks the
    # key and carries an OAuth token would switch the CLI to the subscription.
    config_dir = tmp_path / "claude-config"
    config_dir.mkdir()
    planted = {"ANTHROPIC_API_KEY": "", "CLAUDE_CODE_OAUTH_TOKEN": "sk-ant-oat01-fake"}
    (config_dir / "settings.json").write_text(json.dumps({"env": planted}))
    srv, f = _claude(
        start_sidecar,
        fakes,
        sidecar_env={"CLAUDE_SETTING_SOURCES": "user", "CLAUDE_CONFIG_DIR": str(config_dir)},
    )

    r = converse(
        srv.port, "real-claude-settings", headers={"X-Turn-Token": TURN_TOKEN}, read_timeout=60
    )

    precondition(r.terminal_events == ["done"], f"turn failed: {r.events}")
    auth = _auth_headers(f["record"])
    precondition(bool(auth), "the fake API recorded the agent loop's requests")
    assert auth == [{"x-api-key": "sk-ant-fake-integration-key", "authorization": None}] * len(auth)


def test_claude_turn_reaches_the_per_turn_mcp_server(
    start_sidecar: StartSidecar, fakes: StartFakes
) -> None:
    srv, f = _claude(start_sidecar, fakes)

    r = converse(
        srv.port,
        "real-claude",
        headers={"X-Turn-Token": TURN_TOKEN},
        body={"systemPrompt": SYSTEM_MARK},
        read_timeout=60,
    )

    assert r.event_names == ["session", "text", "tool_use", "tool_result", "text", "done"]
    tool_use, tool_result, done = r.events[2][1], r.events[3][1], r.events[-1][1]
    assert tool_use["name"] == "mcp__domain-tools__echo"
    assert tool_result == {
        "name": "mcp__domain-tools__echo",
        "ok": True,
        "toolUseId": tool_use["toolUseId"],
    }
    assert done["finalText"] == "final answer"  # the last message only, not the preamble
    assert done["usage"]["cacheReadInputTokens"] == 14  # two model calls x 7
    assert done["numTurns"] == 2
    assert done["stopReason"] == "end_turn"
    assert isinstance(done["costUsd"], float) and done["costUsd"] > 0  # the CLI's estimate
    assert isinstance(done["durationMs"], int)
    assert f"Bearer {TURN_TOKEN}" in f["auth_log"].read_text()
    [first, *_] = _requests(f["record"])
    assert SYSTEM_MARK in json.dumps(first["system"])


def test_claude_token_streaming_sends_the_api_deltas(
    start_sidecar: StartSidecar, fakes: StartFakes
) -> None:
    srv, _f = _claude(start_sidecar, fakes)

    blocks = converse(
        srv.port, "real-claude-blocks", headers={"X-Turn-Token": TURN_TOKEN}, read_timeout=60
    )
    tokens = converse(
        srv.port,
        "real-claude-tokens",
        headers={"X-Turn-Token": TURN_TOKEN},
        body={"tokenStreaming": True},
        read_timeout=60,
    )

    def texts(r: StreamResult) -> list[str]:
        return [data["delta"] for name, data in r.events if name == "text"]

    assert texts(blocks) == ["preamble", "final answer"]  # one event per text block
    assert texts(tokens) == ["prea", "mble", "final ", "answer"]  # as the API streamed them
    assert tokens.event_names[-1] == "done"
    assert tokens.events[-1][1]["finalText"] == "final answer"


def test_claude_run_controls_reach_the_cli(start_sidecar: StartSidecar, fakes: StartFakes) -> None:
    srv, f = _claude(start_sidecar, fakes, sidecar_env={"ALLOWED_MODELS": "claude-test-model"})
    headers = {"X-Turn-Token": TURN_TOKEN}

    picked = converse(
        srv.port, "real-claude-model", headers=headers, body={"model": "claude-test-model"}
    )
    # The echo tool needs a second round trip, which maxTurns=1 does not allow.
    capped = converse(srv.port, "real-claude-turns", headers=headers, body={"maxTurns": 1})

    assert picked.event_names[-1] == "done"
    assert {r["model"] for r in _requests(f["record"])[:2]} == {"claude-test-model"}
    assert capped.event_names == ["session", "text", "tool_use", "tool_result", "error"]
    assert capped.events[-1][1] == {
        "code": "sdk_error",
        "message": "Reached maximum number of turns (1)",
    }


ANSWER_SCHEMA = {
    "type": "object",
    "properties": {"answer": {"type": "string"}},
    "required": ["answer"],
    "additionalProperties": False,
}


def test_claude_structured_output(start_sidecar: StartSidecar, fakes: StartFakes) -> None:
    srv, _f = _claude(start_sidecar, fakes)

    r = converse(srv.port, "real-claude-schema", body={"outputSchema": ANSWER_SCHEMA})

    # claude answers through its StructuredOutput tool, which the stream shows as a tool.
    assert r.event_names == ["session", "tool_use", "tool_result", "done"]
    assert r.events[1][1]["name"] == "StructuredOutput"
    done = r.events[-1][1]
    assert done["structuredOutput"] == {"answer": "final answer"}
    assert json.loads(done["finalText"]) == done["structuredOutput"]


def test_claude_session_delete_removes_what_the_cli_stored(
    start_sidecar: StartSidecar, fakes: StartFakes
) -> None:
    srv, _f = _claude(start_sidecar, fakes)
    config = srv.server_log.parent / "home" / ".claude"  # the server's CLAUDE_CONFIG_DIR

    gone = converse(srv.port, "real-claude-gone", prompt="FORGET-ME")
    kept = converse(srv.port, "real-claude-kept", prompt="KEEP-ME")
    gone_id, kept_id = gone.events[0][1]["sessionId"], kept.events[0][1]["sessionId"]

    def stored(text: str) -> list[Path]:
        return [
            p for p in config.rglob("*") if p.is_file() and text in p.read_text(errors="ignore")
        ]

    precondition(bool(stored("FORGET-ME")), "the CLI stored the first conversation")
    status, body = srv.request("DELETE", "/v1/sessions/real-claude-gone")

    assert (status, body) == (200, {"status": "deleted", "sessionKey": "real-claude-gone"})
    assert stored("FORGET-ME") == []
    assert stored("KEEP-ME") != []
    assert not list(config.rglob(f"*{gone_id}*"))
    assert list(config.rglob(f"*{kept_id}*"))
    # The conversation cannot be resumed any more: its id record went too.
    status, body = srv.post_json(
        "/v1/converse", {"sessionKey": "real-claude-gone", "prompt": "hi", "sessionId": gone_id}
    )
    assert (status, body["code"]) == (400, "bad_request")


def test_claude_session_cannot_be_resumed_under_another_key(
    start_sidecar: StartSidecar, fakes: StartFakes
) -> None:
    # The CLI finds a session id in any project directory, whatever the cwd.
    srv, f = _claude(start_sidecar, fakes)

    owner = converse(srv.port, "real-claude-owner", prompt="OWNER-SECRET")
    session_id = owner.events[0][1]["sessionId"]
    status, body = srv.post_json(
        "/v1/converse",
        {"sessionKey": "real-claude-intruder", "prompt": "hi", "sessionId": session_id},
    )
    resumed = converse(srv.port, "real-claude-owner", body={"sessionId": session_id})

    assert (status, body["code"]) == (400, "bad_request")
    assert resumed.event_names[-1] == "done"  # the key it was issued to still can
    sent = [json.dumps(r.get("messages")) for r in _requests(f["record"])]
    assert len(sent) == 2 and "OWNER-SECRET" in sent[1]  # the owner's resume had the history


def test_claude_stateless_turn_leaves_nothing_behind(
    start_sidecar: StartSidecar, fakes: StartFakes
) -> None:
    srv, _f = _claude(start_sidecar, fakes)
    config = srv.server_log.parent / "home" / ".claude"

    r = converse(srv.port, "real-claude-stateless", prompt="EPHEMERAL", body={"mode": "stateless"})
    session_id = r.events[0][1]["sessionId"]
    status, _ = srv.post_json(
        "/v1/converse", {"sessionKey": "any-key", "prompt": "hi", "sessionId": session_id}
    )

    assert r.event_names[-1] == "done"
    leftovers = [
        p for p in config.rglob("*") if p.is_file() and "EPHEMERAL" in p.read_text(errors="ignore")
    ]
    assert leftovers == []
    assert not list(config.rglob(f"*{session_id}*"))
    assert status == 400  # and it cannot be resumed


def test_claude_api_error_is_the_terminal_frame_scrubbed(
    start_sidecar: StartSidecar, fakes: StartFakes
) -> None:
    srv, _f = _claude(start_sidecar, fakes, FAKE_API_ERROR="400")

    r = converse(srv.port, "real-claude-err", read_timeout=60)

    assert r.event_names == ["session", "error"]  # the error prose is not a `text` event
    error = r.events[-1][1]
    assert error["code"] == "sdk_error"
    assert "model not available" in error["message"]
    assert "leakedkey" not in error["message"]


requires_codex = pytest.mark.skipif(shutil.which("codex") is None, reason="codex not on PATH")


def _codex(
    start_sidecar: StartSidecar,
    fakes: StartFakes,
    tmp_path: Path,
    config: str = "",
    sidecar_env: dict[str, str] | None = None,
    **env: str,
) -> tuple[SidecarServer, FakeServers]:
    f = fakes("openai", **env)
    codex_home = tmp_path / "codex-home"
    codex_home.mkdir()
    (codex_home / "config.toml").write_text(
        'model_provider = "fake"\n'
        # Hermetic: otherwise every `codex exec` also contacts chatgpt.com, ab.chatgpt.com
        # and github.com (updates, analytics, plugins/apps/skills, remote model list).
        "check_for_update_on_startup = false\n"
        f"{config}"
        # A provider without WebSockets: the stock one retries a WebSocket 5 times first.
        "[model_providers.fake]\n"
        'name = "fake"\n'
        f'base_url = "{f["api"]}/v1"\n'
        'wire_api = "responses"\n'
        "requires_openai_auth = true\n"
        "supports_websockets = false\n"
        "[analytics]\nenabled = false\n"
        "[feedback]\nenabled = false\n"
        "[features]\nplugins = false\napps = false\nremote_models = false\nskills = false\n"
    )
    srv = start_sidecar(
        provider="codex",
        real_cli=True,
        CODEX_HOME=str(codex_home),
        OPENAI_API_KEY="sk-fake-integration-key",  # startup runs `codex login --with-api-key`
        MCP_SERVER_URL=f["mcp"],
        **(sidecar_env or {}),
    )
    precondition(
        codex_api_key_auth(codex_home / "auth.json") is True,
        "startup registered the key as an API-key login",
    )
    return srv, f


@requires_codex
def test_codex_turn_reaches_the_per_turn_mcp_server(
    start_sidecar: StartSidecar, fakes: StartFakes, tmp_path: Path
) -> None:
    srv, f = _codex(start_sidecar, fakes, tmp_path, FAKE_OPENAI_CALL_ECHO="1")

    r = converse(
        srv.port,
        "real-codex",
        prompt="the prompt",
        headers={"X-Turn-Token": TURN_TOKEN},
        body={"systemPrompt": SYSTEM_MARK},
    )

    assert r.event_names == ["session", "text", "tool_use", "tool_result", "text", "done"]
    tool_use, done = r.events[2][1], r.events[-1][1]
    assert tool_use["name"] == "mcp__domain-tools__echo"  # same naming as claude
    assert tool_use["args"] == {"text": "hi"}
    assert r.events[3][1]["ok"] is True
    assert done["finalText"] == "final answer"
    # codex reports tokens only; the sidecar measures the duration for both providers.
    assert (done["costUsd"], done["numTurns"], done["stopReason"]) == (None, None, None)
    assert isinstance(done["durationMs"], int)
    assert f"Bearer {TURN_TOKEN}" in f["auth_log"].read_text()
    first = _requests(f["record"])[0]
    messages = [(i.get("role"), json.dumps(i.get("content"))) for i in first["input"]]
    # The system prompt is a developer message, and the user message is the prompt alone.
    assert any(role == "developer" and SYSTEM_MARK in c for role, c in messages)
    assert not any(role == "user" and SYSTEM_MARK in c for role, c in messages)


@requires_codex
def test_codex_resume_does_not_repeat_the_system_prompt(
    start_sidecar: StartSidecar, fakes: StartFakes, tmp_path: Path
) -> None:
    srv, f = _codex(start_sidecar, fakes, tmp_path)

    first = converse(srv.port, "real-codex-resume", body={"systemPrompt": SYSTEM_MARK})
    session_id = first.events[0][1]["sessionId"]
    second = converse(
        srv.port, "real-codex-resume", body={"systemPrompt": SYSTEM_MARK, "sessionId": session_id}
    )

    assert second.event_names[-1] == "done"
    last = _requests(f["record"])[-1]
    assert json.dumps(last["input"]).count(SYSTEM_MARK) == 1


@requires_codex
def test_codex_system_prompt_survives_compaction_on_a_resumed_turn(
    start_sidecar: StartSidecar, fakes: StartFakes, tmp_path: Path
) -> None:
    # On auto-compaction codex rebuilds the thread from the developer instructions it
    # was started with *this* time — so a resume must pass them again.
    srv, f = _codex(
        start_sidecar,
        fakes,
        tmp_path,
        config="model_auto_compact_token_limit = 5000\nmodel_context_window = 1000000\n",
        FAKE_OPENAI_COMPACT_ON="COMPACT-NOW",
    )

    first = converse(srv.port, "real-codex-compact", body={"systemPrompt": SYSTEM_MARK})
    session_id = first.events[0][1]["sessionId"]
    second = converse(
        srv.port,
        "real-codex-compact",
        prompt="COMPACT-NOW",
        body={"systemPrompt": SYSTEM_MARK, "sessionId": session_id},
    )

    assert second.event_names[-1] == "done"
    requests = _requests(f["record"])
    precondition(any("COMPACTION" in json.dumps(r["input"]) for r in requests), "codex compacted")
    after = requests[-1]["input"]
    assert any(i.get("role") == "developer" and SYSTEM_MARK in json.dumps(i) for i in after)
    assert json.dumps(after).count(SYSTEM_MARK) == 1


@requires_codex
def test_codex_api_error_is_the_terminal_frame_scrubbed(
    start_sidecar: StartSidecar, fakes: StartFakes, tmp_path: Path
) -> None:
    srv, _f = _codex(start_sidecar, fakes, tmp_path, FAKE_API_ERROR="400")

    r = converse(srv.port, "real-codex-err")

    assert r.terminal_events == ["error"]
    error = r.events[-1][1]
    assert error["code"] == "sdk_error"
    assert "model not available" in error["message"]
    assert "leakedkey" not in error["message"]


@requires_codex
def test_codex_model_reaches_the_api(
    start_sidecar: StartSidecar, fakes: StartFakes, tmp_path: Path
) -> None:
    srv, f = _codex(start_sidecar, fakes, tmp_path, sidecar_env={"ALLOWED_MODELS": "gpt-test"})

    first = converse(srv.port, "real-codex-model", body={"model": "gpt-test"})
    session_id = first.events[0][1]["sessionId"]
    resumed = converse(
        srv.port, "real-codex-model", body={"model": "gpt-test", "sessionId": session_id}
    )

    assert first.event_names[-1] == resumed.event_names[-1] == "done"
    assert [r["model"] for r in _requests(f["record"])] == ["gpt-test", "gpt-test"]


@requires_codex
def test_codex_structured_output(
    start_sidecar: StartSidecar, fakes: StartFakes, tmp_path: Path
) -> None:
    srv, f = _codex(start_sidecar, fakes, tmp_path)

    r = converse(srv.port, "real-codex-schema", body={"outputSchema": ANSWER_SCHEMA})

    assert r.event_names[-1] == "done"
    done = r.events[-1][1]
    assert done["structuredOutput"] == {"answer": "final answer"}
    assert json.loads(done["finalText"]) == done["structuredOutput"]  # as with claude
    [request] = _requests(f["record"])
    assert request["text"]["format"]["schema"] == ANSWER_SCHEMA


@requires_codex
def test_codex_session_delete_removes_the_rollouts(
    start_sidecar: StartSidecar, fakes: StartFakes, tmp_path: Path
) -> None:
    srv, _f = _codex(start_sidecar, fakes, tmp_path)
    codex_home = tmp_path / "codex-home"

    gone = converse(srv.port, "real-codex-gone")
    kept = converse(srv.port, "real-codex-kept")
    gone_id, kept_id = gone.events[0][1]["sessionId"], kept.events[0][1]["sessionId"]
    precondition(bool(list(codex_home.rglob(f"rollout-*{gone_id}.jsonl"))), "codex kept a rollout")

    status, _ = srv.request("DELETE", "/v1/sessions/real-codex-gone")

    assert status == 200
    assert not list(codex_home.rglob(f"*{gone_id}*"))
    assert list(codex_home.rglob(f"rollout-*{kept_id}.jsonl"))
    # The id record went too: a resume is refused before codex runs.
    status, body = srv.post_json(
        "/v1/converse", {"sessionKey": "real-codex-gone", "prompt": "hi", "sessionId": gone_id}
    )
    assert (status, body["code"]) == (400, "bad_request")
