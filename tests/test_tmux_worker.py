"""TmuxWorker: agent runs interactively in a tmux session on this machine.

A FakeTmux plays the tmux server. Like the real receipts hook, it writes
SessionStart / UserPromptSubmit / Stop events and a transcript into the receipts
folder named by the session's AGENT_RECEIPTS_DIR. With trust_dialog=True the pane
shows Claude Code's workspace trust dialog until Down then Enter are pressed.
"""
import json
import shlex
import sys
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from scale.config.schema import (AgentConfig, CodexConfig, SandboxConfig, TmuxConfig, TrackerConfig,
                                 WorkerConfig, WorkflowConfig, WorkspaceConfig)
from scale.publish import PUBLISH_OVERRIDE
from scale.tracker.models import Issue
from scale.worker import receipts_hook
from scale.worker.tmux import TmuxWorker

TRUST_PANE_NO = "Accessing workspace:\n ❯ 1. No, exit\n   2. Yes, I trust this folder\n"
TRUST_PANE_YES = "Accessing workspace:\n   1. No, exit\n ❯ 2. Yes, I trust this folder\n"


def _config(root: Path, publish="agent", turn_timeout_ms=5000, worker_extra=None, **tm) -> WorkflowConfig:
    return WorkflowConfig(
        tracker=TrackerConfig(repo="o/r", api_token="t"),
        workspace=WorkspaceConfig(root=str(root)),
        agent=AgentConfig(publish=publish),
        codex=CodexConfig(turn_timeout_ms=turn_timeout_ms),
        worker=WorkerConfig(tmux=TmuxConfig(start_timeout_s=2, **tm), **(worker_extra or {})),
        prompt_template="Implement {{ issue.title }}.\nOpen a pull request targeting main.",
    )


def _issue() -> Issue:
    return Issue(
        id="i1", identifier="sudoku-s6y", number=1, title="hunt tests", description="d",
        state="active", labels=[], branch_name="scale/sudoku-s6y", url="bd://sudoku-s6y",
        priority=None, created_at=datetime(2026, 1, 1), updated_at=datetime(2026, 1, 1),
    )


class FakeTmux:
    def __init__(self, stop=True, start=True, trust_dialog=False, down_selects_yes=True,
                 usage=({"input_tokens": 10, "output_tokens": 5},), sessions=()):
        self.calls: list[list[str]] = []
        self.stdin: list[str] = []
        self.receipts: Path | None = None
        self.stop, self.start, self.usage = stop, start, usage
        self.trust_dialog, self.down_selects_yes = trust_dialog, down_selects_yes
        self.pane = ""
        self.sessions: set[str] = set(sessions)

    def _emit(self, **ev):
        with open(self.receipts / "events.jsonl", "a") as f:
            f.write(json.dumps({"ts": "t", "session_id": "s1", **ev}) + "\n")

    def new_session(self) -> list[str]:
        return next(c for c in self.calls if c[0] == "new-session")

    async def __call__(self, *args: str, input: str | None = None) -> tuple[int, str, str]:
        a = list(args)
        self.calls.append(a)
        if input is not None:
            self.stdin.append(input)
        cmd = a[0]
        if cmd == "new-session":
            self.sessions.add(a[a.index("-s") + 1])
            env = a[a.index("-e") + 1]
            self.receipts = Path(env.split("=", 1)[1])
            if self.trust_dialog:
                self.pane = TRUST_PANE_NO
            elif self.start:
                self._emit(hook_event_name="SessionStart", source="startup")
            return 0, "", ""
        if cmd == "has-session":
            return (0, "", "") if a[-1].lstrip("=") in self.sessions else (1, "", "no session")
        if cmd == "kill-session":
            self.sessions.discard(a[-1].lstrip("="))
            return 0, "", ""
        if cmd == "capture-pane":
            return 0, self.pane, ""
        if cmd == "send-keys" and a[-1] == "Down" and self.pane == TRUST_PANE_NO and self.down_selects_yes:
            self.pane = TRUST_PANE_YES
        elif cmd == "send-keys" and a[-1] == "Enter" and self.pane == TRUST_PANE_YES:
            self.pane = ""
            self._emit(hook_event_name="SessionStart", source="startup")
        elif cmd == "send-keys" and a[-1] == "Enter" and self.pane == TRUST_PANE_NO:
            self.sessions.clear()  # "No, exit"
        elif cmd == "send-keys" and a[-1] == "Enter" and self.stop:
            self._emit(hook_event_name="UserPromptSubmit", prompt=self.stdin[-1])
            t = self.receipts / "transcript-s1.jsonl"
            t.write_text("".join(json.dumps({"type": "assistant", "message": {"usage": u}}) + "\n" for u in self.usage))
            self._emit(hook_event_name="Stop", last_assistant_message="DONE\nSCALE-STATUS: done")
        return 0, "", ""


def _workspace(path: Path) -> MagicMock:
    ws = AsyncMock()
    ws.prepare = AsyncMock(return_value=path)
    ws.run_before_hook = AsyncMock()
    ws.run_after_hook = AsyncMock()
    return ws


@pytest.fixture
def dirs(tmp_path: Path):
    root = tmp_path / "workspaces"
    wsdir = root / "sudoku-s6y"
    wsdir.mkdir(parents=True)
    return root, wsdir


async def _run(fake: FakeTmux, root: Path, wsdir: Path, events=None, **cfg):
    config = _config(root, **cfg)
    await TmuxWorker(_workspace(wsdir), config, tmux=fake).run(_issue(), config, None, on_event=events.append if events is not None else None)
    return config


@pytest.mark.asyncio
async def test_session_runs_in_workspace_with_per_run_hooks(dirs):
    root, wsdir = dirs
    fake = FakeTmux()
    await _run(fake, root, wsdir)
    ns = fake.new_session()
    assert ns[ns.index("-s") + 1] == "scale-sudoku-s6y"
    assert ns[ns.index("-c") + 1] == str(wsdir)
    assert fake.receipts.is_relative_to(root) and not fake.receipts.is_relative_to(wsdir)  # receipts outside the repo
    command = shlex.split(ns[-1])
    assert command[:2] == ["claude", "--dangerously-skip-permissions"]
    settings = json.loads(Path(command[command.index("--settings") + 1]).read_text())
    hook_cmd = f"{shlex.quote(sys.executable)} -I {shlex.quote(receipts_hook.__file__)}"
    for event in ("SessionStart", "UserPromptSubmit", "Stop", "Notification"):
        assert settings["hooks"][event][0]["hooks"][0]["command"] == hook_cmd


@pytest.mark.asyncio
async def test_prompt_is_pasted_into_own_buffer_and_logged(dirs):
    root, wsdir = dirs
    fake = FakeTmux()
    await _run(fake, root, wsdir)
    prompt = fake.stdin[-1]
    assert "Implement hunt tests." in prompt and PUBLISH_OVERRIDE not in prompt  # publish: agent
    load = next(c for c in fake.calls if c[0] == "load-buffer")
    paste = next(c for c in fake.calls if c[0] == "paste-buffer")
    assert load[load.index("-b") + 1] == "scale-sudoku-s6y"                     # no clash between agents
    assert "-p" in paste and paste[paste.index("-t") + 1] == "scale-sudoku-s6y"  # bracketed paste
    sent = [json.loads(l) for l in (fake.receipts / "sent.jsonl").read_text().splitlines()]
    assert sent[-1]["sender"] == "orchestrator" and sent[-1]["prompt"] == prompt


@pytest.mark.asyncio
async def test_orchestrator_publish_adds_commit_only_override(dirs):
    root, wsdir = dirs
    fake = FakeTmux()
    await _run(fake, root, wsdir, publish="orchestrator")
    assert fake.stdin[-1].endswith(PUBLISH_OVERRIDE)


@pytest.mark.asyncio
async def test_trust_dialog_is_answered_yes(dirs):
    root, wsdir = dirs
    fake = FakeTmux(trust_dialog=True)
    events: list[dict] = []
    await _run(fake, root, wsdir, events=events)
    keys = [c[-1] for c in fake.calls if c[0] == "send-keys"]
    assert keys[:2] == ["Down", "Enter"]
    assert {"type": "scale:final", "message": "DONE\nSCALE-STATUS: done"} in events


@pytest.mark.asyncio
async def test_trust_dialog_never_confirms_no(dirs):
    root, wsdir = dirs
    fake = FakeTmux(trust_dialog=True, down_selects_yes=False)
    with pytest.raises(RuntimeError, match="trust"):
        await _run(fake, root, wsdir)
    assert "Enter" not in [c[-1] for c in fake.calls if c[0] == "send-keys"]
    assert not fake.sessions


@pytest.mark.asyncio
async def test_usage_final_message_and_session_killed(dirs):
    root, wsdir = dirs
    fake = FakeTmux(usage=({"input_tokens": 10, "output_tokens": 5}, {"input_tokens": 3, "output_tokens": 2}))
    events: list[dict] = []
    await _run(fake, root, wsdir, events=events)
    usage = [e["message"]["usage"] for e in events if e.get("type") == "assistant"]
    assert usage == [{"input_tokens": 10, "output_tokens": 5}, {"input_tokens": 3, "output_tokens": 2}]
    assert {"type": "scale:final", "message": "DONE\nSCALE-STATUS: done"} in events
    assert fake.calls[-1][0] == "kill-session" and not fake.sessions


@pytest.mark.asyncio
async def test_stale_session_is_replaced(dirs):
    root, wsdir = dirs
    fake = FakeTmux(sessions={"scale-sudoku-s6y"})
    await _run(fake, root, wsdir)
    first_kill = next(i for i, c in enumerate(fake.calls) if c[0] == "kill-session")
    assert first_kill < fake.calls.index(fake.new_session())


@pytest.mark.asyncio
async def test_turn_timeout_raises_and_cleans_up(dirs):
    root, wsdir = dirs
    fake = FakeTmux(stop=False)
    with pytest.raises(RuntimeError, match="timed out"):
        await _run(fake, root, wsdir, turn_timeout_ms=1500)
    assert not fake.sessions


@pytest.mark.asyncio
async def test_session_must_start(dirs):
    root, wsdir = dirs
    with pytest.raises(RuntimeError, match="did not start"):
        await _run(FakeTmux(start=False), root, wsdir)


@pytest.mark.asyncio
async def test_keep_session(dirs):
    root, wsdir = dirs
    fake = FakeTmux()
    await _run(fake, root, wsdir, keep_session=True)
    assert fake.sessions == {"scale-sudoku-s6y"}


@pytest.mark.asyncio
async def test_workspace_hooks_run(dirs):
    root, wsdir = dirs
    ws = _workspace(wsdir)
    config = _config(root)
    await TmuxWorker(ws, config, tmux=FakeTmux()).run(_issue(), config, None)
    ws.run_before_hook.assert_awaited_once()
    ws.run_after_hook.assert_awaited_once()


def test_orchestrator_picks_tmux_worker(dirs):
    from scale.orchestrator.core import Orchestrator
    root, _ = dirs
    assert isinstance(Orchestrator(_config(root), AsyncMock(), AsyncMock())._make_worker(), TmuxWorker)


@pytest.mark.parametrize("extra", [{"ssh_hosts": ["h1"]}, {"sandbox": SandboxConfig()}])
def test_tmux_excludes_other_worker_kinds(dirs, extra):
    root, _ = dirs
    with pytest.raises(ValueError, match="tmux"):
        _config(root, worker_extra=extra)
