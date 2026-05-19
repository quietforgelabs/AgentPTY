#!/usr/bin/env python3
import json
import os
import re
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict


def main() -> int:
    try:
        payload = json.load(sys.stdin)
    except json.JSONDecodeError as error:
        print(f"invalid hook payload: {error}", file=sys.stderr)
        return 2

    if not isinstance(payload, dict):
        print("invalid hook payload: expected JSON object", file=sys.stderr)
        return 2

    payload = dict(payload)
    session_id = os.environ.get("AGENTPTY_SESSION_ID") or payload.get("session_id") or "unknown"
    payload["session_id"] = session_id

    event = {
        "time": time.time(),
        "session_id": session_id,
        "event": os.environ.get("AGENTPTY_HOOK_EVENT", "stop"),
        "payload": payload,
    }

    hook_url = os.environ.get("AGENTPTY_HOOK_URL")
    if hook_url:
        _post_event(hook_url, event)
    else:
        _write_signal_file(event)

    return 0


def _post_event(url: str, event: Dict[str, Any]) -> None:
    request = urllib.request.Request(
        url,
        data=json.dumps(event["payload"]).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=5):
        return


def _write_signal_file(event: Dict[str, Any]) -> None:
    signal_dir = Path(os.environ.get("AGENTPTY_STOP_SIGNAL_DIR", "/tmp"))
    signal_dir.mkdir(parents=True, exist_ok=True)

    safe_session_id = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(event["session_id"]))
    signal_path = signal_dir / f"claude-stop-{safe_session_id}.json"
    temp_path = signal_path.with_suffix(".json.tmp")
    temp_path.write_text(json.dumps(event, sort_keys=True), encoding="utf-8")
    temp_path.replace(signal_path)


if __name__ == "__main__":
    raise SystemExit(main())
