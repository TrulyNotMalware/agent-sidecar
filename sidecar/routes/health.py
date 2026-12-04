import asyncio
import os
import shutil
from pathlib import Path

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from ..claude_runner import ClaudePolicy, has_api_credential
from ..codex_runner import codex_api_key_auth, codex_auth_file
from ..config import Settings
from ..deps import SettingsDep
from ..models import HealthStatus

router = APIRouter()


@router.get("/healthz")
async def healthz() -> HealthStatus:
    return HealthStatus(status="ok")


@router.get("/readyz")
async def readyz(settings: SettingsDep) -> JSONResponse:
    failures = await asyncio.to_thread(_readyz_checks, settings)
    if failures:
        body = HealthStatus(status="error", detail="; ".join(failures)).model_dump()
        return JSONResponse(body, status_code=503)
    return JSONResponse(HealthStatus(status="ok").model_dump(), status_code=200)


def _readyz_checks(settings: Settings) -> list[str]:
    """What keeps the provider CLI from serving a turn (stat calls: run off the loop)."""
    failures: list[str] = []
    if settings.provider == "codex":
        if not _codex_binary_ready():
            failures.append("codex binary not found on PATH")
        if not _codex_identity_ready(settings):
            failures.append(
                "no codex API key (set OPENAI_API_KEY so startup writes $CODEX_HOME/auth.json; "
                "a ChatGPT login or an unreadable file there is refused — check the "
                "codex.auth startup log)"
            )
    else:
        if not _binary_ready():
            failures.append("claude CLI not found (neither bundled with the SDK nor on PATH)")
        if not _identity_ready(settings):
            failures.append(
                "no anthropic API key (set ANTHROPIC_API_KEY or, for a gateway, "
                "ANTHROPIC_AUTH_TOKEN; subscription logins are not used)"
            )
    return failures


def _binary_ready() -> bool:
    return _claude_cli_path() is not None


def _claude_cli_path() -> str | None:
    """The CLI the Agent SDK will run: its bundled binary first, then `claude` on PATH."""
    try:
        import claude_agent_sdk
    except ImportError:
        return shutil.which("claude")
    name = "claude.exe" if os.name == "nt" else "claude"
    bundled = Path(claude_agent_sdk.__file__).parent / "_bundled" / name
    return str(bundled) if bundled.is_file() else shutil.which("claude")


def _identity_ready(settings: Settings) -> bool:
    """True if the claude CLI has an API credential: turns fail without one."""
    return has_api_credential(ClaudePolicy.from_settings(settings))


def _codex_binary_ready() -> bool:
    return shutil.which("codex") is not None


# Env credentials codex reads at request time — only if passed through (allowlisted env).
# OPENAI_API_KEY is not one of them: codex only uses it via `codex login` (auth.json).
_CODEX_ENV_CREDENTIALS = ("CODEX_API_KEY",)


def _codex_identity_ready(settings: Settings) -> bool:
    """True if the codex CLI will authenticate with an API key.

    codex runs with an allowlisted environment, so it authenticates from auth.json,
    materialized from OPENAI_API_KEY at startup by ensure_codex_auth(). A bare
    OPENAI_API_KEY therefore only counts once that file exists — if materialization
    failed, the pod must not report ready. A ChatGPT login there never counts: turns
    refuse it. Without auth.json, an env credential listed in CODEX_ENV_PASSTHROUGH
    counts, since codex sees it.
    """
    api_key = codex_api_key_auth(codex_auth_file())
    if api_key is not None:
        return api_key
    passthrough = set(settings.codex_env_passthrough_names)
    return any(os.environ.get(v) for v in _CODEX_ENV_CREDENTIALS if v in passthrough)
