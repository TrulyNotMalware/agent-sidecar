import json
from collections.abc import AsyncGenerator, Sequence
from pathlib import Path
from typing import Any, cast

import pytest
from claude_agent_sdk import ClaudeAgentOptions, Message, ResultMessage

from sidecar import claude_runner
from sidecar.claude_runner import ClaudePolicy
from sidecar.errors import ApiError, ErrorCode
from sidecar.events import DoneEvent, RunnerEvent, SessionEvent, TextEvent, TurnSpec


@pytest.fixture(autouse=True)
def _api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Turns refuse to start without an API credential; give every test one."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-unit-test")
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)


def _install_fake_query(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Replace claude_agent_sdk.query; record the options the runner built."""
    import claude_agent_sdk

    seen: dict[str, Any] = {}

    async def fake_query(
        *, prompt: str, options: ClaudeAgentOptions
    ) -> AsyncGenerator[Message, None]:
        seen["options"] = options
        mcp = options.mcp_servers
        if isinstance(mcp, str) and Path(mcp).is_file():
            seen["mcp_file_content"] = Path(mcp).read_text()
            seen["mcp_file_mode"] = Path(mcp).stat().st_mode & 0o777
        settings = options.settings
        if settings is not None and Path(settings).is_file():
            seen["settings_file_content"] = json.loads(Path(settings).read_text())
            seen["settings_file_mode"] = Path(settings).stat().st_mode & 0o777
        system = options.system_prompt
        if isinstance(system, dict):
            system_file = Path(cast("dict[str, str]", system)["path"])
            if system_file.is_file():
                seen["system_file_content"] = system_file.read_text()
                seen["system_file_mode"] = system_file.stat().st_mode & 0o777
        return
        yield  # type: ignore[unreachable]  # makes this an async generator like the real query()

    monkeypatch.setattr(claude_agent_sdk, "query", fake_query)
    return seen


async def _run(
    spec: TurnSpec | None = None, *, policy: ClaudePolicy | None = None
) -> list[RunnerEvent]:
    spec = TurnSpec(prompt="hi") if spec is None else spec
    return [ev async for ev in claude_runner.run_turn(spec, cwd=Path("/tmp"), policy=policy)]


async def test_turn_token_goes_to_a_private_file_not_inline_json(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _install_fake_query(monkeypatch)

    await _run(
        TurnSpec(
            prompt="hi",
            mcp_server_url="https://app.example/mcp",
            mcp_server_name="tools",
            turn_token="tok-secret",
        )
    )

    mcp = seen["options"].mcp_servers
    # A str is passed to the CLI as a path; a dict would be inlined on argv.
    assert isinstance(mcp, str)
    assert "tok-secret" not in mcp
    assert "Bearer tok-secret" in seen["mcp_file_content"]
    assert seen["mcp_file_mode"] == 0o600
    assert not Path(mcp).exists()  # removed once the turn ends
    assert seen["options"].allowed_tools == ["mcp__tools"]


async def test_static_config_path_is_passed_through_unchanged(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    static = tmp_path / "mcp.json"
    static.write_text('{"mcpServers": {}}')
    seen = _install_fake_query(monkeypatch)

    await _run(TurnSpec(prompt="hi", mcp_config_path=static))

    assert seen["options"].mcp_servers == str(static)
    assert static.exists()


async def test_sidecar_secrets_are_blanked_in_the_cli_env(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _install_fake_query(monkeypatch)

    await _run()

    assert seen["options"].env["BEARER_SECRET"] == ""
    assert seen["options"].env["OPENAI_API_KEY"] == ""


async def test_the_subscription_token_is_blanked_in_the_cli_env(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "oauth-token")
    seen = _install_fake_query(monkeypatch)

    await _run()

    assert seen["options"].env["CLAUDE_CODE_OAUTH_TOKEN"] == ""


@pytest.mark.parametrize(
    "withheld",
    [
        (),
        ("ANTHROPIC_API_KEY",),  # a key blanked in the CLI's env does not count either
    ],
)
async def test_no_api_credential_fails_the_turn_before_the_cli_starts(
    monkeypatch: pytest.MonkeyPatch, withheld: tuple[str, ...]
) -> None:
    # The CLI would otherwise fall back to a subscription login (token or keychain).
    if not withheld:
        monkeypatch.delenv("ANTHROPIC_API_KEY")
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "oauth-token")
    seen = _install_fake_query(monkeypatch)

    with pytest.raises(ApiError) as exc_info:
        await _run(policy=ClaudePolicy(withheld_env=withheld))

    assert exc_info.value.code == ErrorCode.SDK_ERROR
    assert exc_info.value.message == claude_runner.NO_API_CREDENTIAL
    assert "options" not in seen  # the CLI never started


async def test_loaded_settings_cannot_unpin_the_credentials(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A settings file's `env` applies over the CLI's environment; --settings (flag
    # settings) outranks user, project and local ones, so it pins the credentials.
    monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "oauth-token")
    seen = _install_fake_query(monkeypatch)

    await _run(
        policy=ClaudePolicy(setting_sources=("user", "project"), anthropic_api_key="sk-ant-key")
    )

    assert seen["settings_file_content"] == {
        "env": {
            "ANTHROPIC_API_KEY": "sk-ant-key",
            "ANTHROPIC_AUTH_TOKEN": "",
            "CLAUDE_CODE_OAUTH_TOKEN": "",
        }
    }
    assert seen["settings_file_mode"] == 0o600  # it carries the key
    assert not Path(seen["options"].settings).exists()  # removed once the turn ends


async def test_without_setting_sources_no_settings_file(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _install_fake_query(monkeypatch)

    await _run()

    assert seen["options"].settings is None


async def test_a_gateway_auth_token_is_an_api_credential(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    monkeypatch.setenv("ANTHROPIC_AUTH_TOKEN", "gateway-token")
    seen = _install_fake_query(monkeypatch)

    await _run()

    assert "options" in seen


async def test_extra_withheld_names_are_blanked_too(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _install_fake_query(monkeypatch)

    await _run(policy=ClaudePolicy(withheld_env=("AZURE_OPENAI_KEY",)))

    assert seen["options"].env["AZURE_OPENAI_KEY"] == ""
    assert seen["options"].env["BEARER_SECRET"] == ""


async def test_default_policy_is_explicit_and_hermetic(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _install_fake_query(monkeypatch)

    await _run()

    options = seen["options"]
    assert options.permission_mode == "dontAsk"
    assert options.setting_sources == []  # no ~/.claude or project settings/hooks/plugins
    assert "strict-mcp-config" in options.extra_args  # no MCP servers from elsewhere
    assert options.tools is None  # CLI default built-in toolset (operator choice)


async def test_configured_mcp_servers_are_pre_approved(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    static = tmp_path / "mcp.json"
    static.write_text('{"mcpServers": {"domain-tools": {}, "search.v2": {}, "tools": {}}}')
    seen = _install_fake_query(monkeypatch)

    await _run(
        TurnSpec(
            prompt="hi",
            mcp_config_path=static,
            mcp_server_url="https://app.example/mcp",
            mcp_server_name="tools",
            turn_token="tok",
        ),
        policy=ClaudePolicy(allowed_tools=("WebFetch",)),
    )

    assert seen["options"].allowed_tools == [
        "WebFetch",
        "mcp__domain-tools",
        "mcp__search_v2",  # normalized like the CLI's tool names
        "mcp__tools",  # static and per-turn server share a name: listed once
    ]


async def test_tools_can_be_restricted_or_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _install_fake_query(monkeypatch)

    await _run(policy=ClaudePolicy(tools=()))
    assert seen["options"].tools == []

    await _run(
        policy=ClaudePolicy(
            tools=("Read", "Grep"), permission_mode="default", setting_sources=("project",)
        )
    )
    assert seen["options"].tools == ["Read", "Grep"]
    assert seen["options"].permission_mode == "default"
    assert seen["options"].setting_sources == ["project"]


async def test_disallowed_tools_are_passed_through(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _install_fake_query(monkeypatch)

    await _run(policy=ClaudePolicy(disallowed_tools=("mcp__domain-tools__delete_all", "WebFetch")))

    assert seen["options"].disallowed_tools == ["mcp__domain-tools__delete_all", "WebFetch"]


async def test_restricted_mode_is_opt_in(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _install_fake_query(monkeypatch)

    await _run()
    assert "restricted" not in seen["options"].extra_args

    await _run(policy=ClaudePolicy(restricted=True))
    assert "restricted" in seen["options"].extra_args


def _install_failing_query(
    monkeypatch: pytest.MonkeyPatch,
    exc: Exception,
    *messages: Message,
    stderr: Sequence[str] = (),
) -> None:
    import claude_agent_sdk

    async def fake_query(
        *, prompt: str, options: ClaudeAgentOptions
    ) -> AsyncGenerator[Message, None]:
        for line in stderr:
            assert options.stderr is not None
            options.stderr(line)  # what the SDK does with each line the CLI writes
        for m in messages:
            yield m
        raise exc

    monkeypatch.setattr(claude_agent_sdk, "query", fake_query)


def _install_query(monkeypatch: pytest.MonkeyPatch, *messages: Message) -> None:
    import claude_agent_sdk

    async def fake_query(
        *, prompt: str, options: ClaudeAgentOptions
    ) -> AsyncGenerator[Message, None]:
        for m in messages:
            yield m

    monkeypatch.setattr(claude_agent_sdk, "query", fake_query)


async def test_done_carries_cost_turns_and_stop_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    result = ResultMessage(
        subtype="success",
        duration_ms=1,
        duration_api_ms=1,
        is_error=False,
        num_turns=2,
        session_id="s",
        stop_reason="end_turn",
        total_cost_usd=0.0123,
        usage={"input_tokens": 5, "output_tokens": 7},
        result="answer",
    )
    _install_query(monkeypatch, result)

    [*_, done] = await _run()

    assert done == DoneEvent(
        final_text="answer",
        input_tokens=5,
        output_tokens=7,
        cache_read_input_tokens=None,
        cache_creation_input_tokens=None,
        cost_usd=0.0123,
        num_turns=2,
        stop_reason="end_turn",
    )


def _success_result(result: str = "answer") -> ResultMessage:
    return ResultMessage(
        subtype="success",
        duration_ms=1,
        duration_api_ms=1,
        is_error=False,
        num_turns=1,
        session_id="s",
        usage={"input_tokens": 1, "output_tokens": 1},
        result=result,
    )


def _stream_event(event: dict[str, object]) -> Message:
    from claude_agent_sdk import StreamEvent

    return StreamEvent(uuid="u", session_id="s", event=event)


async def test_token_streaming_sends_api_deltas_instead_of_blocks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from claude_agent_sdk import AssistantMessage, TextBlock

    def delta(text: str) -> Message:
        return _stream_event(
            {
                "type": "content_block_delta",
                "index": 0,
                "delta": {"type": "text_delta", "text": text},
            }
        )

    messages = [
        _stream_event({"type": "message_start", "message": {}}),
        delta("hel"),
        _stream_event(
            {
                "type": "content_block_delta",
                "index": 1,
                "delta": {"type": "input_json_delta", "partial_json": "{}"},
            }
        ),
        delta("lo"),
        AssistantMessage(content=[TextBlock(text="hello")], model="m"),
        _success_result(result=""),
    ]
    _install_query(monkeypatch, *messages)
    seen = _install_fake_query_options(monkeypatch)

    events = await _run(TurnSpec(prompt="hi", token_streaming=True))

    assert seen["options"].include_partial_messages is True
    assert [e for e in events if isinstance(e, TextEvent)] == [
        TextEvent(delta="hel"),
        TextEvent(delta="lo"),
    ]
    assert isinstance(events[0], SessionEvent)
    done = events[-1]
    assert isinstance(done, DoneEvent)
    assert done.final_text == "hello"  # from the blocks, which are not re-sent


async def test_without_token_streaming_one_text_event_per_block(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from claude_agent_sdk import AssistantMessage, TextBlock

    _install_query(
        monkeypatch,
        AssistantMessage(content=[TextBlock(text="hello")], model="m"),
        _success_result(),
    )
    seen = _install_fake_query_options(monkeypatch)

    events = await _run()

    assert seen["options"].include_partial_messages is False
    assert [e for e in events if isinstance(e, TextEvent)] == [TextEvent(delta="hello")]


def _install_fake_query_options(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Record the options of whichever fake query() is installed."""
    import claude_agent_sdk

    seen: dict[str, Any] = {}
    inner = claude_agent_sdk.query

    def recording(*, prompt: str, options: ClaudeAgentOptions) -> AsyncGenerator[Message, None]:
        seen["options"] = options
        return cast("AsyncGenerator[Message, None]", inner(prompt=prompt, options=options))

    monkeypatch.setattr(claude_agent_sdk, "query", recording)
    return seen


def _error_result(subtype: str = "success", errors: list[str] | None = None) -> ResultMessage:
    return ResultMessage(
        subtype=subtype,
        duration_ms=1,
        duration_api_ms=1,
        is_error=True,
        num_turns=1,
        session_id="s",
        errors=errors,
    )


async def test_error_result_raised_by_the_sdk_is_the_clients_to_see(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from claude_agent_sdk import ResultError

    data = {"subtype": "success", "result": "Prompt is too long", "is_error": True}
    _install_failing_query(
        monkeypatch, ResultError("Claude Code returned an error result: …", data, exit_code=1)
    )

    with pytest.raises(ApiError) as exc_info:
        await _run()

    assert exc_info.value.code is ErrorCode.SDK_ERROR
    assert exc_info.value.message == "Prompt is too long"
    assert exc_info.value.detail is None


async def test_error_result_message_wins_over_the_sdk_restating_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from claude_agent_sdk import ResultError

    result = _error_result(subtype="error_max_turns", errors=["Reached max turns (3)"])
    _install_failing_query(monkeypatch, ResultError("restated", {}, exit_code=1), result)

    with pytest.raises(ApiError) as exc_info:
        await _run()

    assert exc_info.value.message == "Reached max turns (3)"


async def test_cli_failure_keeps_stderr_and_output_off_the_wire(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from claude_agent_sdk import CLIJSONDecodeError, ProcessError

    _install_failing_query(
        monkeypatch,
        ProcessError("Command failed", 2, "Check stderr output for details"),
        stderr=["starting", "fatal: cannot reach the API"],
    )
    with pytest.raises(ApiError) as exc_info:
        await _run()
    assert exc_info.value.message == "claude CLI failed (ProcessError, exit code 2)"
    assert exc_info.value.detail is not None
    assert exc_info.value.detail.endswith("stderr: starting\nfatal: cannot reach the API")

    bad_line = '{"type":"assistant","text":"the user\'s private words'
    _install_failing_query(monkeypatch, CLIJSONDecodeError(bad_line, ValueError("bad json")))
    with pytest.raises(ApiError) as exc_info:
        await _run()
    assert exc_info.value.message == "claude CLI failed (CLIJSONDecodeError)"
    assert exc_info.value.detail is not None
    assert "private words" not in exc_info.value.detail  # conversation content


async def test_system_prompt_goes_to_a_private_file_not_argv(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = _install_fake_query(monkeypatch)

    await _run(TurnSpec(prompt="hi", system_prompt="Answer tersely."))

    system = seen["options"].system_prompt
    assert system["type"] == "file"  # --system-prompt-file, not --system-prompt <text>
    assert seen["system_file_content"] == "Answer tersely."
    assert seen["system_file_mode"] == 0o600
    assert not Path(system["path"]).exists()  # removed once the turn ends


async def test_settings_api_key_reaches_the_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    # Settings may read it from .env, which the CLI's inherited environment lacks.
    monkeypatch.delenv("ANTHROPIC_API_KEY")
    seen = _install_fake_query(monkeypatch)

    await _run(policy=ClaudePolicy(anthropic_api_key="sk-ant-from-dotenv"))

    assert seen["options"].env["ANTHROPIC_API_KEY"] == "sk-ant-from-dotenv"


async def test_api_error_prose_is_not_streamed_as_text(monkeypatch: pytest.MonkeyPatch) -> None:
    # The CLI reports an API failure as a synthetic assistant message, then an error
    # result: only the (scrubbed) terminal frame should carry it.
    from claude_agent_sdk import AssistantMessage, ResultError, TextBlock

    synthetic = AssistantMessage(
        content=[TextBlock(text="API Error: 401 invalid x-api-key")],
        model="x",
        error="authentication_failed",
    )
    data = {"subtype": "success", "result": "API Error: 401 invalid x-api-key"}
    _install_failing_query(monkeypatch, ResultError("…", data, exit_code=1), synthetic)

    events: list[RunnerEvent] = []
    with pytest.raises(ApiError) as exc_info:
        async for ev in claude_runner.run_turn(TurnSpec(prompt="hi"), cwd=Path("/tmp")):
            events.append(ev)  # noqa: PERF401 — the raise lands mid-stream; what came before matters

    assert events == []
    assert exc_info.value.message == "API Error: 401 invalid x-api-key"


async def test_stderr_lines_are_capped_in_length_and_number(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from claude_agent_sdk import ProcessError

    logged: list[tuple[str, dict[str, object]]] = []

    class Recorder:
        def info(self, event: str, **kw: object) -> None:
            logged.append((event, kw))

        warning = info

    monkeypatch.setattr(claude_runner, "log", Recorder())
    cap, count = claude_runner._STDERR_LINE_CHARS, claude_runner._STDERR_LOG_LINES
    _install_failing_query(
        monkeypatch, ProcessError("Command failed", 1, None), stderr=["x" * 50_000] * (count + 5)
    )

    with pytest.raises(ApiError):
        await _run()

    lines = [str(kw["line"]) for event, kw in logged if event == "claude.stderr"]
    assert len(lines) == count
    assert {len(line) for line in lines} == {cap}
    assert [event for event, _ in logged].count("claude.stderr_not_logged") == 1


async def test_run_controls_reach_the_cli_options(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _install_fake_query(monkeypatch)

    await _run()
    assert (seen["options"].model, seen["options"].max_turns) == (None, None)
    assert seen["options"].max_budget_usd is None

    await _run(TurnSpec(prompt="hi", model="claude-a", max_turns=3, max_budget_usd=0.25))
    assert (seen["options"].model, seen["options"].max_turns) == ("claude-a", 3)
    assert seen["options"].max_budget_usd == 0.25


async def test_output_schema_asks_the_cli_for_structured_output(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    schema = {"type": "object", "properties": {"answer": {"type": "string"}}}
    result = ResultMessage(
        subtype="success",
        duration_ms=1,
        duration_api_ms=1,
        is_error=False,
        num_turns=1,
        session_id="s",
        result="",
        structured_output={"answer": "42"},
    )
    _install_query(monkeypatch, result)
    seen = _install_fake_query_options(monkeypatch)

    [*_, done] = await _run(TurnSpec(prompt="hi", output_schema=schema))

    assert seen["options"].output_format == {"type": "json_schema", "schema": schema}
    assert isinstance(done, DoneEvent)
    assert done.structured_output == {"answer": "42"}


async def test_a_result_without_the_requested_structured_output_fails_the_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _install_query(monkeypatch, _success_result())

    with pytest.raises(ApiError) as exc_info:
        await _run(TurnSpec(prompt="hi", output_schema={"type": "object"}))

    assert exc_info.value.message == "claude returned no structured output"


async def test_a_stateless_turn_leaves_nothing_under_the_config_dir(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from claude_agent_sdk import AssistantMessage, SystemMessage, TextBlock

    from sidecar.claude_runner import claude_project_dir

    config = tmp_path / "claude"
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(config))
    cwd = tmp_path / "stateless-ws"
    cwd.mkdir()
    sid = "01a0ec1c-14d2-7d12-aaa7-47100d58f161"
    project = claude_project_dir(cwd)
    assert project is not None
    kept = config / "projects" / "-another-workspace" / "9b2e4c1d-0000-4000-8000-000000000000.jsonl"
    for path in (project / f"{sid}.jsonl", config / "file-history" / sid / "v1", kept):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("what the CLI stored")
    init = SystemMessage(subtype="init", data={"session_id": sid})
    answer = AssistantMessage(content=[TextBlock(text="hi")], model="m")

    async def run(*, ephemeral: bool) -> None:
        _install_query(monkeypatch, init, answer, _success_result())
        async for _ in claude_runner.run_turn(TurnSpec(prompt="hi", ephemeral=ephemeral), cwd=cwd):
            pass

    await run(ephemeral=False)
    assert (project / f"{sid}.jsonl").exists()  # a session-mode turn keeps its transcript

    await run(ephemeral=True)
    assert not project.exists()
    assert not (config / "file-history" / sid).exists()
    assert kept.exists()  # other sessions are not touched
