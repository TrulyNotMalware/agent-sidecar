"""Manual e2e smoke: drives the runner directly against the real CLI (no HTTP server needed).

Loads .env.local then .env if present, so you can put credentials there
without touching shell state. PROVIDER selects the backend; it runs on the
provider's API key only, as the sidecar does (subscription logins are refused):

    claude  ANTHROPIC_API_KEY (or ANTHROPIC_AUTH_TOKEN, a gateway's bearer)
    codex   OPENAI_API_KEY, registered in a throwaway CODEX_HOME, so a
            `codex login` of your own in ~/.codex is neither used nor touched

Usage:
    cp .env.example .env.local          # fill in your API keys once
    .venv/bin/python scripts/smoke.py
    .venv/bin/python scripts/smoke.py "your custom prompt"
    PROVIDER=codex .venv/bin/python scripts/smoke.py "hello"

Costs a small amount of API credit per run — not wired into pytest.
"""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
import tempfile
from pathlib import Path

from sidecar.events import Runner, TurnSpec

_ROOT = Path(__file__).parent.parent


def _load_env() -> None:
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    # .env.local takes precedence; .env is the fallback — neither overwrites
    # vars already set in the shell environment.
    load_dotenv(_ROOT / ".env.local", override=False)
    load_dotenv(_ROOT / ".env", override=False)


_load_env()

PROVIDER = os.environ.get("PROVIDER", "claude")
PROMPT = sys.argv[1] if len(sys.argv) > 1 else "Reply with exactly the word: PONG"
_API_KEY_VAR = "OPENAI_API_KEY" if PROVIDER == "codex" else "ANTHROPIC_API_KEY"


async def main() -> int:
    from sidecar import claude_runner, codex_runner

    run_turn: Runner = codex_runner.run_turn if PROVIDER == "codex" else claude_runner.run_turn

    keyed = (
        bool(os.environ.get(_API_KEY_VAR))
        if PROVIDER == "codex"
        else claude_runner.has_api_credential(claude_runner.ClaudePolicy())
    )
    if not keyed:
        print(f"FAILED: PROVIDER={PROVIDER} requires {_API_KEY_VAR}", file=sys.stderr)
        return 2
    if PROVIDER != "codex":
        return await _smoke(run_turn)
    # Same path as the server: auth.json materialized from the key.
    os.environ["CODEX_HOME"] = tempfile.mkdtemp(prefix="sidecar-smoke-codex-")
    try:
        return await _smoke(run_turn)
    finally:
        shutil.rmtree(os.environ["CODEX_HOME"], ignore_errors=True)  # holds the API key


async def _smoke(run_turn: Runner) -> int:
    if PROVIDER == "codex":
        from sidecar.codex_runner import ensure_codex_auth

        if not await ensure_codex_auth():
            print("FAILED: `codex login --with-api-key` did not produce auth.json", file=sys.stderr)
            return 2

    print(f"provider : {PROVIDER}")
    print(f"auth     : {_API_KEY_VAR}")
    print(f"prompt   : {PROMPT!r}")
    print("-" * 48)

    done = False
    with tempfile.TemporaryDirectory(prefix="sidecar-smoke-") as td:
        try:
            async with asyncio.timeout(60):
                async for ev in run_turn(TurnSpec(prompt=PROMPT), cwd=Path(td)):
                    print(f"{type(ev).__name__:>16s}  {ev}")
                    done = done or type(ev).__name__ == "DoneEvent"
        except Exception as exc:  # noqa: BLE001 — a smoke script reports whatever failed
            print(f"\nFAILED: {type(exc).__name__}: {exc}", file=sys.stderr)
            return 1
    if not done:
        print("\nFAILED: the turn ended without a DoneEvent", file=sys.stderr)
        return 1

    print("-" * 48)
    print("ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
