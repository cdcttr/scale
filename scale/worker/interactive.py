"""Drive one interactive Claude Code turn in a tmux session.

Shared by TmuxWorker (tmux on this machine) and ColimaWorker (tmux inside a sandbox
box). The caller supplies a `tmux(*args, input=None)` coroutine that runs a tmux
command wherever the session lives and returns its stdout (raising on failure), and
an `alive()` coroutine. Claude Code hooks (scale/worker/receipts_hook.py, or the
box image's own) append events to <receipts>/events.jsonl; this module:

  1. starts the agent command in a detached tmux session;
  2. answers the workspace trust dialog if it appears (only by choosing
     "Yes, I trust this folder"; the default option exits);
  3. waits for SessionStart, pastes the prompt (bracketed paste, so newlines don't
     submit early) and records it in <receipts>/sent.jsonl (prompts not listed
     there were typed by a human);
  4. waits for the Stop hook, then reports the final message and per-message token
     usage from the transcripts the hook copied into the receipts folder.
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Awaitable, Callable, Optional, Sequence

logger = logging.getLogger(__name__)

TmuxFn = Callable[..., Awaitable[str]]
AliveFn = Callable[[], Awaitable[bool]]

POLL_S = 0.5
KEY_DELAY_S = 0.3
TRUST_PROMPT = "Yes, I trust this folder"
_TRUST_SELECTED = re.compile(r"❯\s*(\d+\.\s*)?Yes, I trust this folder")


def read_events(path: Path, offset: int) -> tuple[list[dict], int]:
    """Complete JSON lines appended to `path` since `offset`, and the new offset."""
    if not path.exists():
        return [], offset
    with open(path, "rb") as f:
        f.seek(offset)
        data = f.read()
    complete = data[: data.rfind(b"\n") + 1] if b"\n" in data else b""
    events = []
    for line in complete.splitlines():
        try:
            events.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return events, offset + len(complete)


async def _pane(tmux: TmuxFn, target: str) -> str:
    try:
        return await tmux("capture-pane", "-p", "-t", target)
    except RuntimeError:
        return ""


async def _answer_trust_dialog(tmux: TmuxFn, target: str, label: str) -> bool:
    """If the trust dialog is showing, move to "Yes, I trust this folder" and confirm.
    Returns True once it has answered."""
    if TRUST_PROMPT not in await _pane(tmux, target):
        return False
    await tmux("send-keys", "-t", target, "Down")
    await asyncio.sleep(KEY_DELAY_S)
    if not _TRUST_SELECTED.search(await _pane(tmux, target)):
        raise RuntimeError(f"agent session {label} is asking to trust its folder and the 'Yes' option could not be selected")
    await tmux("send-keys", "-t", target, "Enter")
    logger.info("agent session %s: accepted the workspace trust dialog", label)
    return True


async def run_interactive_turn(
    *,
    tmux: TmuxFn,
    alive: AliveFn,
    target: str,
    new_session_args: Sequence[str],
    receipts: Path,
    prompt: str,
    start_timeout_s: float,
    turn_timeout_s: float,
    label: str,
    emit: Callable[[dict], None],
) -> dict:
    """Run one prompt to its Stop hook. `new_session_args` go after
    `tmux new-session -d -s <target> -x 220 -y 50` and end with the agent command.
    Returns the Stop event."""
    events_path = receipts / "events.jsonl"
    offset = 0

    def drain() -> list[dict]:
        nonlocal offset
        evs, offset = read_events(events_path, offset)
        for ev in evs:
            emit({"type": "scale:hook", "event": ev.get("hook_event_name"), "data": ev})
        return evs

    await tmux("new-session", "-d", "-s", target, "-x", "220", "-y", "50", *new_session_args)

    deadline = time.monotonic() + start_timeout_s
    trust_answered = False
    while not any(ev.get("hook_event_name") == "SessionStart" for ev in drain()):
        if time.monotonic() > deadline or not await alive():
            raise RuntimeError(f"agent session {label} did not start within {start_timeout_s:.0f}s")
        if not trust_answered:
            trust_answered = await _answer_trust_dialog(tmux, target, label)
        await asyncio.sleep(POLL_S)

    with open(receipts / "sent.jsonl", "a") as f:
        f.write(json.dumps({"ts": datetime.now(timezone.utc).isoformat(),
                            "sender": "orchestrator", "prompt": prompt}) + "\n")
    await tmux("load-buffer", "-b", target, "-", input=prompt)
    await tmux("paste-buffer", "-p", "-d", "-b", target, "-t", target)
    await asyncio.sleep(POLL_S)
    await tmux("send-keys", "-t", target, "Enter")
    logger.info("agent session %s: prompt sent (receipts %s)", label, receipts)

    deadline = time.monotonic() + turn_timeout_s
    stop: Optional[dict] = None
    while stop is None:
        stop = next((ev for ev in drain() if ev.get("hook_event_name") == "Stop"), None)
        if stop is not None:
            break
        if time.monotonic() > deadline:
            raise RuntimeError(f"agent turn {label} timed out after {turn_timeout_s:.0f}s")
        if not await alive():
            raise RuntimeError(f"agent session {label} exited before the turn finished")
        await asyncio.sleep(POLL_S)

    emit({"type": "scale:final", "message": stop.get("last_assistant_message") or ""})
    for t in receipts.glob("transcript-*.jsonl"):
        for line in t.read_text(errors="replace").splitlines():
            try:
                entry = json.loads(line)
            except json.JSONDecodeError:
                continue
            usage = (entry.get("message") or {}).get("usage") if entry.get("type") == "assistant" else None
            if usage:
                emit({"type": "assistant", "message": {"usage": usage}})
    logger.info("agent session %s: turn finished: %s", label, (stop.get("last_assistant_message") or "")[:200])
    return stop
