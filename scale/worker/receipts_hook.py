"""Claude Code hook installed by interactive workers (scale/worker/interactive.py).

Run as `python -I <this file>`, so it imports nothing from the agent's workspace:
stdlib only. Appends each hook payload, stamped with a UTC timestamp, to
$AGENT_RECEIPTS_DIR/events.jsonl. On Stop it also copies the session transcript
into the receipts folder. It prints nothing, because UserPromptSubmit stdout
would be injected into the prompt, and it never fails the hook.
"""
from __future__ import annotations

import json
import os
import shutil
import sys
from datetime import datetime, timezone
from pathlib import Path


def main() -> None:
    receipts = Path(os.environ.get("AGENT_RECEIPTS_DIR", "/receipts"))
    try:
        payload = json.loads(sys.stdin.read())
        if not isinstance(payload, dict):
            return
        receipts.mkdir(parents=True, exist_ok=True)
        ts = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        with open(receipts / "events.jsonl", "a") as f:
            f.write(json.dumps({"ts": ts, **payload}) + "\n")
        if payload.get("hook_event_name") == "Stop":
            transcript = Path(payload.get("transcript_path") or "")
            if transcript.is_file():
                shutil.copyfile(transcript, receipts / f"transcript-{payload.get('session_id') or 'unknown'}.jsonl")
    except Exception:
        pass


if __name__ == "__main__":
    main()
