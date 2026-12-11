"""TmuxWorker: run the agent interactively in a tmux session on this machine.

Like ColimaWorker without the box: an interactive `claude` in tmux session
"scale-<issue>", working directly in the issue's workspace, so an operator can watch
(`tmux attach -r -t scale-<issue>`) or steer (drop -r). There is no sandbox: the agent
runs as the operator with the operator's credentials, the same trust as LocalWorker,
so either publish mode works.

Each run writes a settings file into its receipts folder that installs
scale/worker/receipts_hook.py for SessionStart, UserPromptSubmit, Stop and
Notification, and launches the agent with `--settings <that file>`: the operator's
own ~/.claude settings are left alone. The turn is driven by
scale/worker/interactive.py, the same code ColimaWorker uses.

New workspaces trigger Claude Code's "trust this folder" dialog; the shared driver
answers it, and Claude Code records that answer in ~/.claude.json as usual.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import shlex
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Awaitable, Callable, Optional

from scale.config.schema import WorkflowConfig
from scale.prompt.renderer import render_prompt
from scale.publish import apply_publish_mode
from scale.tracker.models import Issue
from scale.worker import receipts_hook
from scale.worker.base import Worker
from scale.worker.interactive import run_interactive_turn
from scale.workspace.manager import WorkspaceManager, sanitize_identifier

logger = logging.getLogger(__name__)

CmdFn = Callable[..., Awaitable[tuple[int, str, str]]]
HOOK_EVENTS = ("SessionStart", "UserPromptSubmit", "Stop", "Notification")


def session_name(identifier: str) -> str:
    return "scale-" + re.sub(r"[^A-Za-z0-9_-]", "-", sanitize_identifier(identifier))


async def run_tmux(*args: str, input: Optional[str] = None) -> tuple[int, str, str]:
    proc = await asyncio.create_subprocess_exec(
        "tmux", *args,
        stdin=asyncio.subprocess.PIPE if input is not None else asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    out, err = await proc.communicate(input.encode() if input is not None else None)
    return proc.returncode or 0, out.decode(errors="replace"), err.decode(errors="replace")


def hook_settings() -> dict:
    command = f"{shlex.quote(sys.executable)} -I {shlex.quote(receipts_hook.__file__)}"
    return {"hooks": {e: [{"hooks": [{"type": "command", "command": command}]}] for e in HOOK_EVENTS}}


class TmuxWorker(Worker):
    def __init__(self, workspace: WorkspaceManager, config: WorkflowConfig,
                 tmux: Optional[CmdFn] = None) -> None:
        tm = config.worker.tmux
        if tm is None:
            raise ValueError("TmuxWorker needs worker.tmux in the config")
        self._workspace = workspace
        self._config = config
        self._tm = tm
        self._root = Path(config.workspace.root).expanduser().resolve()
        self._cmd = tmux or run_tmux

    async def _tmux(self, *args: str, input: Optional[str] = None) -> str:
        rc, out, err = await self._cmd(*args, input=input)
        if rc != 0:
            raise RuntimeError(f"tmux {args[0]} failed (exit {rc}): {err.strip()[:300]}")
        return out

    async def _alive(self, session: str) -> bool:
        rc, _, _ = await self._cmd("has-session", "-t", f"={session}")
        return rc == 0

    async def _kill(self, session: str) -> None:
        await self._cmd("kill-session", "-t", f"={session}")

    async def run(
        self,
        issue: Issue,
        config: WorkflowConfig,
        attempt: Optional[int],
        on_event: Optional[Callable[[dict], None]] = None,
        previous_attempt_summary: Optional[str] = None,
    ) -> None:
        emit = on_event or (lambda e: None)
        workspace_path = await self._workspace.prepare(issue)
        await self._workspace.run_before_hook(issue)

        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        receipts = self._root / "_receipts" / sanitize_identifier(issue.identifier) / f"{stamp}-a{attempt or 1}"
        receipts.mkdir(parents=True, exist_ok=True)
        settings = receipts / "settings.json"
        settings.write_text(json.dumps(hook_settings(), indent=2))
        session = session_name(issue.identifier)
        tm = self._tm

        if await self._alive(session):
            logger.warning("issue_identifier=%s replacing leftover tmux session %s", issue.identifier, session)
            await self._kill(session)
        try:
            prompt = apply_publish_mode(
                render_prompt(config.prompt_template, issue, attempt, previous_attempt_summary), config
            )
            await run_interactive_turn(
                tmux=self._tmux, alive=lambda: self._alive(session), target=session,
                new_session_args=[
                    "-c", str(workspace_path),
                    "-e", f"AGENT_RECEIPTS_DIR={receipts}",
                    f"{tm.agent_command} --settings {shlex.quote(str(settings))}",
                ],
                receipts=receipts, prompt=prompt,
                start_timeout_s=tm.start_timeout_s, turn_timeout_s=config.codex.turn_timeout_ms / 1000,
                label=f"{session} ({issue.identifier})", emit=emit,
            )
        finally:
            if not tm.keep_session:
                await self._kill(session)
            await self._workspace.run_after_hook(issue)
