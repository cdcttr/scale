"""scale/worker/receipts_hook.py: the Claude Code hook that interactive workers install.

It runs as a separate process (python -I <file>), reads the hook payload on stdin,
and appends it to $AGENT_RECEIPTS_DIR/events.jsonl. On Stop it copies the transcript
into the receipts folder. It must print nothing: UserPromptSubmit stdout is injected
into the prompt.
"""
import json
import subprocess
import sys
from pathlib import Path

from scale.worker import receipts_hook

HOOK = Path(receipts_hook.__file__)


def _run(payload: dict, receipts: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        [sys.executable, "-I", str(HOOK)],
        input=json.dumps(payload), capture_output=True, text=True,
        env={"AGENT_RECEIPTS_DIR": str(receipts), "PATH": "/usr/bin:/bin"},
    )


def test_appends_event_with_millisecond_utc_timestamp(tmp_path):
    receipts = tmp_path / "r"
    p = _run({"hook_event_name": "UserPromptSubmit", "prompt": "hi"}, receipts)
    assert p.returncode == 0 and p.stdout == ""
    [ev] = [json.loads(l) for l in (receipts / "events.jsonl").read_text().splitlines()]
    assert ev["hook_event_name"] == "UserPromptSubmit" and ev["prompt"] == "hi"
    assert len(ev["ts"]) == len("2026-12-11T04:00:04.123Z") and ev["ts"].endswith("Z")


def test_stop_copies_transcript(tmp_path):
    receipts = tmp_path / "r"
    transcript = tmp_path / "t.jsonl"
    transcript.write_text('{"type":"assistant"}\n')
    _run({"hook_event_name": "Stop", "session_id": "s9", "transcript_path": str(transcript)}, receipts)
    assert (receipts / "transcript-s9.jsonl").read_text() == '{"type":"assistant"}\n'


def test_garbage_input_is_ignored_quietly(tmp_path):
    receipts = tmp_path / "r"
    p = subprocess.run([sys.executable, "-I", str(HOOK)], input="not json", capture_output=True,
                       text=True, env={"AGENT_RECEIPTS_DIR": str(receipts)})
    assert p.returncode == 0 and p.stdout == "" and p.stderr == ""
