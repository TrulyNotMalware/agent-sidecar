import asyncio
import contextlib
import json
import os
import signal
from collections.abc import AsyncGenerator, AsyncIterator, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import CodexSandbox
from .errors import ApiError, ErrorCode, provider_message
from .events import (
    DoneEvent,
    RunnerEvent,
    SessionEvent,
    TextEvent,
    ToolResultEvent,
    ToolUseEvent,
    TurnSpec,
)
from .mcp import mcp_tool_name, private_file
from .observability.logging import get_logger
from .session import is_session_id

log = get_logger("sidecar.codex")

_MCP_TOKEN_ENV_VAR = "SIDECAR_MCP_TURN_TOKEN"
_LOGIN_TIMEOUT_SEC = 30
# stdout carries one JSON event per line; a single line can be huge (a command's
# aggregated output). Lines past this size are skipped, not fatal.
_MAX_EVENT_LINE_BYTES = 8 * 1024 * 1024
_STDERR_TAIL_BYTES = 4096
# Below Linux's MAX_ARG_STRLEN (128 KiB) for a single argv string.
_MAX_ARG_BYTES = 100_000
_TERM_GRACE_SEC = 2.0
_KILL_WAIT_SEC = 5.0
_EXIT_WAIT_SEC = 5.0


def codex_home() -> Path:
    """Where codex keeps its state: $CODEX_HOME, else ~/.codex."""
    configured = os.environ.get("CODEX_HOME")
    return Path(configured) if configured else Path.home() / ".codex"


def codex_auth_file() -> Path:
    """$CODEX_HOME/auth.json: `codex login` writes, and `codex exec` reads, this file,
    so readiness, startup materialization and the turn check look at nothing else."""
    return codex_home() / "auth.json"


def codex_session_files(session_ids: Iterable[str]) -> list[Path]:
    """The rollouts (transcripts) codex stored for these thread ids.

    codex files them by date, `sessions/YYYY/MM/DD/rollout-<time>-<thread id>.jsonl`
    (`archived_sessions/` once archived). Ids that are not UUIDs are skipped.
    """
    home = codex_home()
    found: list[Path] = []
    for sid in filter(is_session_id, session_ids):
        for kept in ("sessions", "archived_sessions"):
            found += (home / kept).rglob(f"rollout-*{sid}.jsonl")
    return found


# codex may authenticate with an API key only. forced_login_method makes codex refuse a
# ChatGPT login (and delete it: run_turn refuses one before codex sees it, so a
# developer's own ~/.codex login is not lost); the file store keeps codex to the
# auth.json the sidecar checked, not a login in the OS keyring.
_FILE_CREDENTIAL_STORE = ("-c", 'cli_auth_credentials_store="file"')
_API_KEY_LOGIN_ONLY = ("-c", 'forced_login_method="api"', *_FILE_CREDENTIAL_STORE)
NOT_AN_API_KEY_LOGIN = (
    "codex's auth.json holds no API key (a ChatGPT login, or a file it cannot read): set "
    "OPENAI_API_KEY and give the sidecar a CODEX_HOME of its own"
)


def codex_api_key_auth(path: Path) -> bool | None:
    """Whether the auth.json at `path` holds an API key: None when there is none, False
    for any other login (ChatGPT tokens) and for a file that cannot be read as one.

    `codex login --with-api-key` writes {"auth_mode": "apikey", "OPENAI_API_KEY": ...};
    a ChatGPT login writes its tokens. A key is required either way (codex refuses
    "apikey" without one); without "auth_mode", a key and no tokens count.
    """
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        return False
    if not isinstance(data, dict):
        return False
    key = data.get("OPENAI_API_KEY")
    if not isinstance(key, str) or not key:
        return False
    mode = data.get("auth_mode")
    return mode == "apikey" if mode is not None else not data.get("tokens")


async def ensure_codex_auth() -> bool:
    """Materialize the codex auth state from OPENAI_API_KEY.

    codex-cli does not send OPENAI_API_KEY from the environment at request
    time; the key must be registered once via `codex login --with-api-key`,
    which writes $CODEX_HOME/auth.json. No-op when auth.json already holds an
    API key or no key is present. Another login there (ChatGPT) is left as it
    is, never overwritten: turns refuse it. Returns True when auth.json holds
    an API key afterwards.
    """
    path = codex_auth_file()
    existing = await asyncio.to_thread(codex_api_key_auth, path)
    if existing is not None:
        if not existing:
            log.warning("codex.auth_not_api_key", path=str(path))
        return existing
    key = os.environ.get("OPENAI_API_KEY")
    if not key:
        return False
    try:
        proc = await asyncio.create_subprocess_exec(
            "codex",
            *_FILE_CREDENTIAL_STORE,
            "login",
            "--with-api-key",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
            start_new_session=True,
        )
    except FileNotFoundError:
        return False  # /readyz reports the missing binary
    try:
        await asyncio.wait_for(proc.communicate(key.encode()), _LOGIN_TIMEOUT_SEC)
    except TimeoutError:
        await _terminate(proc)
        return False
    return proc.returncode == 0 and await asyncio.to_thread(codex_api_key_auth, path) is True


# codex and the shell commands the model runs inherit only these. The sidecar's own
# secrets (BEARER_SECRET, provider API keys) stay out: auth comes from CODEX_HOME.
_ENV_ALLOWLIST = frozenset(
    {
        "PATH",
        "HOME",
        "USER",
        "LOGNAME",
        "SHELL",
        "TERM",
        "LANG",
        "LANGUAGE",
        "TZ",
        "TMPDIR",
        "TMP",
        "TEMP",
        "CODEX_HOME",
        "RUST_LOG",
        "XDG_CONFIG_HOME",
        "XDG_CACHE_HOME",
        "XDG_DATA_HOME",
        "XDG_STATE_HOME",
        # CA bundles: codex's own first, then what tools run by the model look at.
        "CODEX_CA_CERTIFICATE",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        "GIT_SSL_CAINFO",
        "PIP_CERT",
        "NODE_EXTRA_CA_CERTS",
        "NODE_OPTIONS",  # the npm `codex` entry point is a node wrapper (e.g. --use-openssl-ca)
        # Org/project attribution headers. OPENAI_BASE_URL only reaches tools the model runs:
        # codex ignores it (0.153/0.159) — a gateway goes in config.toml (openai_base_url).
        "OPENAI_BASE_URL",
        "OPENAI_ORGANIZATION",
        "OPENAI_PROJECT",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
        "ALL_PROXY",
        "http_proxy",
        "https_proxy",
        "no_proxy",
        "all_proxy",
    }
)
_ENV_ALLOWLIST_PREFIXES = ("LC_",)


def _child_env(passthrough: tuple[str, ...], extra: dict[str, str]) -> dict[str, str]:
    allowed = _ENV_ALLOWLIST | set(passthrough)
    env = {
        k: v for k, v in os.environ.items() if k in allowed or k.startswith(_ENV_ALLOWLIST_PREFIXES)
    }
    env.update(extra)
    return env


@dataclass(frozen=True, slots=True, kw_only=True)
class CodexPolicy:
    """The operator's policy for codex turns, built once from Settings (see _get_runner)."""

    # Always passed as `codex exec --sandbox`, so a config.toml cannot change the mode.
    sandbox: CodexSandbox = "read-only"
    # Env var names codex may inherit on top of _ENV_ALLOWLIST (a custom provider's key).
    env_passthrough: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True, kw_only=True)
class _Invocation:
    """One `codex exec` run: argv, what goes to stdin, and the child's environment."""

    cmd: list[str]
    stdin_prompt: str
    env: dict[str, str]


def _invocation(
    spec: TurnSpec, policy: CodexPolicy, *, output_schema_path: Path | None = None
) -> _Invocation:
    # Session workspaces are plain scratch dirs; without the flag `codex exec`
    # refuses to run outside a trusted git repository. --sandbox is always explicit
    # so a config.toml cannot change the sandbox mode, nor the login method.
    cmd = ["codex", "exec", "--json", "--skip-git-repo-check", "--sandbox", policy.sandbox]
    cmd += _API_KEY_LOGIN_ONLY
    if spec.ephemeral:
        cmd.append("--ephemeral")  # stateless: no rollout that could be resumed later
    if spec.model is not None:
        cmd += ["--model", spec.model]  # an ALLOWED_MODELS entry, never free-form input
    if output_schema_path is not None:
        cmd += ["--output-schema", str(output_schema_path)]

    # Per-turn MCP scoping: inject a streamable-HTTP server via dotted `-c` TOML
    # overrides and hand codex the bearer through an env var (never on argv).
    # Tool calls must be pre-approved ("approve"; "auto"/"prompt" cancel in headless
    # exec mode) — authorization is enforced server-side per call via the turn token.
    # Known limitation (codex 0.142.3): shell_environment_policy.exclude does not hide
    # the env var from model-run shell commands, so the model can read its own turn
    # token. Acceptable: the token is short-TTL and the model already holds the same
    # tool-call authority the token grants.
    env_extra: dict[str, str] = {}
    if spec.mcp_server_url is not None and spec.turn_token is not None:
        env_extra[_MCP_TOKEN_ENV_VAR] = spec.turn_token
        # The name is validated as a bare TOML key ([A-Za-z0-9_-]+); values are quoted.
        server = f"mcp_servers.{spec.mcp_server_name}"
        cmd += [
            "-c",
            f"{server}.url={_toml_string(spec.mcp_server_url)}",
            "-c",
            f"{server}.bearer_token_env_var={_toml_string(_MCP_TOKEN_ENV_VAR)}",
            "-c",
            f"{server}.default_tools_approval_mode={_toml_string('approve')}",
        ]

    # The system prompt becomes codex's developer instructions: a developer message at
    # the head of the thread, not part of every turn's prompt. It is passed on every
    # turn: on resume codex keeps the thread's message (a different value is ignored,
    # so nothing is duplicated), but when it auto-compacts it rebuilds the history
    # from the value passed in — without it the system prompt would be gone from then
    # on (checked with codex 0.153, 0.159 and 0.172). A changed CLAUDE.md or systemPrompt
    # therefore reaches new sessions, and resumed ones once codex compacts.
    stdin_prompt = spec.prompt
    if spec.system_prompt:
        instructions = f"developer_instructions={_toml_string(spec.system_prompt)}"
        if len(instructions.encode()) <= _MAX_ARG_BYTES:
            cmd += ["-c", instructions]
        elif not spec.resume_session_id:
            # Too long for one argv string (Linux: 128 KiB): send it with the first
            # prompt. (It then survives compaction only as far as codex keeps that
            # user message.)
            log.warning("codex.system_prompt_in_prompt", bytes=len(instructions.encode()))
            stdin_prompt = f"{spec.system_prompt}\n\n{spec.prompt}"

    # The prompt goes through stdin ("-"): no ARG_MAX limit and never visible in `ps`.
    # "--" ends option parsing, so a resume id can never be read as a flag either.
    if spec.resume_session_id:
        cmd += ["resume", "--", spec.resume_session_id, "-"]
    else:
        cmd += ["--", "-"]

    return _Invocation(
        cmd=cmd, stdin_prompt=stdin_prompt, env=_child_env(policy.env_passthrough, env_extra)
    )


async def run_turn(
    spec: TurnSpec, *, cwd: Path, policy: CodexPolicy | None = None
) -> AsyncGenerator[RunnerEvent, None]:
    """Drive one `codex exec` turn and yield internal events.

    No timeout here: the caller bounds the turn (sidecar.turn.Turn) and cancels the
    task iterating this generator once; the process group is then terminated.
    `spec.mcp_config_path` is unused: static MCP servers are claude-only, codex reads
    its own config.toml.

    A ChatGPT login in $CODEX_HOME/auth.json fails the turn before codex starts
    (NOT_AN_API_KEY_LOGIN).
    """
    policy = CodexPolicy() if policy is None else policy
    if await asyncio.to_thread(codex_api_key_auth, codex_auth_file()) is False:
        raise ApiError(ErrorCode.SDK_ERROR, NOT_AN_API_KEY_LOGIN)
    async with contextlib.AsyncExitStack() as cleanup:
        schema_path = None
        if spec.output_schema is not None:
            # codex takes the schema as a file only (--output-schema <FILE>).
            schema_file = private_file("output-schema.json", json.dumps(spec.output_schema))
            schema_path = await cleanup.enter_async_context(schema_file)
        run = _invocation(spec, policy, output_schema_path=schema_path)
        structured = spec.output_schema is not None
        # aclosing makes closing this generator kill the process now, in this task.
        async with contextlib.aclosing(_stream(run, cwd=cwd, structured=structured)) as events:
            async for ev in events:
                yield ev


class _Tail:
    """The last `limit` bytes written — enough for an error message, bounded memory."""

    def __init__(self, limit: int) -> None:
        self._limit = limit
        self._buf = bytearray()

    def append(self, chunk: bytes) -> None:
        self._buf += chunk
        del self._buf[: max(0, len(self._buf) - self._limit)]

    def text(self, chars: int = 400) -> str:
        return self._buf.decode(errors="replace")[-chars:]


@dataclass(slots=True)
class _Progress:
    """What codex's event stream has told us so far."""

    # finalText is the last agent message, as claude's result is its last message;
    # earlier ones (e.g. before a tool call) were streamed as `text`.
    last_message: str = ""
    completed: bool = False
    # The last `type: "error"` event. Not terminal by itself: codex reports transient
    # trouble that way too ("Reconnecting... 2/5" while falling back from WebSocket to
    # HTTPS). Kept for the error message if the turn then ends without a result.
    last_error: str | None = None
    # The turn asked for structured output: the last message is JSON to parse.
    structured: bool = False


async def _spawn(run: _Invocation, *, cwd: Path) -> asyncio.subprocess.Process:
    try:
        return await asyncio.create_subprocess_exec(
            *run.cmd,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=cwd,
            env=run.env,
            # Own process group: shell commands and MCP servers codex starts (and the
            # native binary behind the npm node wrapper) are terminated with it.
            start_new_session=True,
        )
    except OSError as exc:  # not installed, not executable, …
        raise ApiError(
            ErrorCode.SDK_ERROR,
            f"codex could not be started ({type(exc).__name__})",
            detail=f"{type(exc).__name__}: {exc}",
        ) from exc


async def _stream(
    run: _Invocation, *, cwd: Path, structured: bool = False
) -> AsyncGenerator[RunnerEvent, None]:
    proc = await _spawn(run, cwd=cwd)
    # PIPE was requested for all three, so none is None.
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    stderr_tail = _Tail(_STDERR_TAIL_BYTES)
    stderr_task = asyncio.create_task(_drain(proc.stderr, stderr_tail))
    # Written concurrently with reading stdout: if codex ever produced a pipe's worth
    # of output before reading stdin, a sequential write would deadlock both sides.
    stdin_task = asyncio.create_task(_send_prompt(proc.stdin, run.stdin_prompt))
    progress = _Progress(structured=structured)

    try:
        async for line in _ndjson_lines(proc.stdout):
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict):
                continue
            if (ev := _translate_event(event, progress)) is not None:
                yield ev
        await _exit_status(proc, stderr_task, stderr_tail, progress)
    except ApiError:
        raise
    except Exception as exc:
        raise ApiError(
            ErrorCode.SDK_ERROR,
            f"codex runner failed ({type(exc).__name__})",
            detail=f"{type(exc).__name__}: {exc}",
        ) from exc
    finally:
        # Kill first so the pipes close, then reap the helpers; no step may raise,
        # or the rest of the cleanup would be skipped.
        await _terminate(proc)
        await _finish(stdin_task)
        await _finish(stderr_task)


def _translate_event(event: dict[str, Any], progress: _Progress) -> RunnerEvent | None:
    """The runner event one codex JSON event amounts to, if any; raises on turn.failed."""
    ev_type = event.get("type")
    if ev_type == "thread.started":
        thread_id = event.get("thread_id")
        return SessionEvent(session_id=thread_id) if thread_id else None
    if ev_type == "item.started":
        return _tool_use_from_item(event.get("item") or {})
    if ev_type == "item.completed":
        item = event.get("item") or {}
        if item.get("type") != "agent_message":
            return _tool_result_from_item(item)
        text = item.get("text") or ""
        if not text:
            return None
        progress.last_message = text
        return TextEvent(delta=text)
    if ev_type == "turn.completed":
        progress.completed = True
        usage = event.get("usage") or {}
        structured_output = _structured_output(progress) if progress.structured else None
        return DoneEvent(
            final_text=progress.last_message,
            # OpenAI semantics: input_tokens includes the cached ones.
            input_tokens=int(usage.get("input_tokens") or 0),
            output_tokens=int(usage.get("output_tokens") or 0),
            cache_read_input_tokens=usage.get("cached_input_tokens"),
            cache_creation_input_tokens=usage.get("cache_write_input_tokens"),
            structured_output=structured_output,
        )
    if ev_type == "turn.failed":
        raise ApiError(ErrorCode.SDK_ERROR, provider_message(_failure_text(event)))
    if ev_type == "error":
        progress.last_error = event.get("message") or "codex error"
    return None


async def _exit_status(
    proc: asyncio.subprocess.Process,
    stderr_task: asyncio.Task[None],
    stderr_tail: _Tail,
    progress: _Progress,
) -> None:
    """stdout has closed: wait (bounded) for codex to exit and raise what went wrong."""
    # Bounded: on Python 3.12 wait() only returns once every pipe is closed, and a
    # leftover process can hold stderr open. returncode is set at exit regardless.
    with contextlib.suppress(TimeoutError):
        await asyncio.wait_for(asyncio.shield(proc.wait()), _EXIT_WAIT_SEC)
    if proc.returncode is None:
        raise ApiError(ErrorCode.SDK_ERROR, "codex closed its output but did not exit")
    await _terminate(proc)  # sweep leftovers now so they cannot hold stderr open
    await _finish(stderr_task)
    if proc.returncode != 0:
        # What codex reported goes to the client; its stderr only to the log.
        reported = f": {provider_message(progress.last_error)}" if progress.last_error else ""
        tail = stderr_tail.text()
        raise ApiError(
            ErrorCode.SDK_ERROR,
            f"codex exited with code {proc.returncode}{reported}",
            detail=f"stderr: {tail}" if tail.strip() else None,
        )
    if not progress.completed:
        raise ApiError(
            ErrorCode.SDK_ERROR,
            provider_message(progress.last_error)
            if progress.last_error
            else "codex ended without turn.completed",
        )


def _structured_output(progress: _Progress) -> object:
    """The last agent message, which --output-schema makes a JSON document."""
    try:
        return json.loads(progress.last_message)
    except json.JSONDecodeError:
        raise ApiError(
            ErrorCode.SDK_ERROR, "codex's final message is not the requested JSON"
        ) from None


def _failure_text(event: dict[str, Any]) -> str:
    """turn.failed carries {"error": {"message": ...}}; tolerate a bare string too."""
    error = event.get("error")
    message = error.get("message") if isinstance(error, dict) else error
    return message if isinstance(message, str) and message.strip() else "turn failed"


def _toml_string(value: str) -> str:
    """A TOML basic string for a `-c key=value` override.

    JSON string escapes are valid TOML, except that ensure_ascii would emit surrogate
    pairs (TOML rejects them) and DEL, which TOML requires escaped, is left raw.
    """
    return json.dumps(value, ensure_ascii=False).replace("\x7f", "\\u007f")


async def _send_prompt(stdin: asyncio.StreamWriter, prompt: str) -> None:
    try:
        stdin.write(prompt.encode())
        await stdin.drain()
    except (BrokenPipeError, ConnectionResetError):
        pass  # codex exited early; its exit code / stderr tell the story
    finally:
        stdin.close()


async def _ndjson_lines(reader: asyncio.StreamReader) -> AsyncIterator[bytes]:
    buf = bytearray()
    skipping = False
    while chunk := await reader.read(65536):
        start = 0
        while (newline := chunk.find(b"\n", start)) != -1:
            if not skipping:
                buf += chunk[start:newline]
                if buf.strip():
                    yield bytes(buf)
            buf.clear()
            skipping = False
            start = newline + 1
        if not skipping:
            buf += chunk[start:]
            if len(buf) > _MAX_EVENT_LINE_BYTES:
                log.warning("codex.event_line_skipped", over_bytes=_MAX_EVENT_LINE_BYTES)
                buf.clear()
                skipping = True
    if buf.strip() and not skipping:
        yield bytes(buf)


async def _drain(reader: asyncio.StreamReader, tail: _Tail) -> None:
    while chunk := await reader.read(65536):
        tail.append(chunk)


async def _finish(task: asyncio.Task[None]) -> None:
    """Wait (bounded) for a helper task; its failure never reaches the caller's cleanup.

    asyncio.wait never raises the task's exception, but does let a cancellation of the
    *calling* task through (e.g. drain's force-cancel) instead of swallowing it.
    """
    if not task.done():
        await asyncio.wait({task}, timeout=1.0)
    if not task.done():
        task.cancel()
        await asyncio.wait({task})
    if not task.cancelled():
        task.exception()  # mark retrieved; helpers only feed the error message


def _signal_group(pid: int, sig: int) -> None:
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(pid, sig)


async def _terminate(proc: asyncio.subprocess.Process) -> None:
    """Stop codex's process group with bounded waits (never raises).

    The group holds the npm node wrapper, the native codex binary and anything else
    left in it. codex runs model shell commands in their own session (setsid), so
    those are outside the group — codex itself is responsible for them.
    """
    if proc.returncode is None:
        _signal_group(proc.pid, signal.SIGTERM)
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(asyncio.shield(proc.wait()), _TERM_GRACE_SEC)
    # Always sweep: a member that ignored SIGTERM, or outlived a natural exit, goes now.
    # Safe: a process group id is never reused while any member is alive; an empty
    # group just yields ESRCH.
    _signal_group(proc.pid, signal.SIGKILL)
    if proc.returncode is None:
        # Bounded: on Python 3.12 wait() only returns once every pipe is closed.
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(asyncio.shield(proc.wait()), _KILL_WAIT_SEC)


def _tool_use_from_item(item: dict[str, Any]) -> ToolUseEvent | None:
    item_type = item.get("type")
    tool_id = item.get("id")

    if item_type == "mcp_tool_call":
        return ToolUseEvent(
            name=_mcp_name(item), args=item.get("arguments") or {}, tool_use_id=tool_id
        )
    if item_type == "command_execution":
        return ToolUseEvent(
            name="shell", args={"command": item.get("command") or ""}, tool_use_id=tool_id
        )
    return None


def _tool_result_from_item(item: dict[str, Any]) -> ToolResultEvent | None:
    item_type = item.get("type")
    tool_id = item.get("id")

    if item_type == "mcp_tool_call":
        ok = item.get("status") == "completed" and item.get("error") is None
        return ToolResultEvent(name=_mcp_name(item), ok=ok, tool_use_id=tool_id)
    if item_type == "command_execution":
        exit_code = item.get("exit_code")
        ok = isinstance(exit_code, int) and exit_code == 0
        return ToolResultEvent(name="shell", ok=ok, tool_use_id=tool_id)
    return None


def _mcp_name(item: dict[str, Any]) -> str:
    """`mcp__<server>__<tool>`, the name claude reports for the same tool."""
    tool = item.get("tool") or "unknown"
    server = item.get("server")
    return mcp_tool_name(server, tool) if server else tool
