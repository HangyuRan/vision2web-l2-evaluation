#!/usr/bin/env python3
"""Surface a missing launcher after a local app becomes runnable."""
import fcntl
import hashlib
import json
from pathlib import Path
import sys
import tempfile


WORKSPACE = Path("/workspace")
IGNORED = {"node_modules", "resources", "prototypes", "assets", "public", "dist", "build"}
FOLLOWUP_AFTER = 16


def app_roots(root):
    yield root
    for child in sorted(root.iterdir()):
        if child.is_dir() and not child.name.startswith(".") and child.name not in IGNORED:
            yield child


def runnable_root(root):
    for path in app_roots(root):
        if (path / "dist/index.html").is_file():
            return path
        if (path / "index.html").is_file() and (
            (path / "node_modules/vite/bin/vite.js").is_file()
            or (path == root and not (path / "package.json").exists())
        ):
            return path
    return None


def feedback(event):
    if not isinstance(event, dict) or event.get("hook_event_name") != "PostToolUse":
        return None
    session = event.get("session_id")
    if not isinstance(session, str) or not session:
        return None
    launcher = WORKSPACE / "start.sh"
    if launcher.is_file() and launcher.stat().st_size:
        return None
    app = runnable_root(WORKSPACE)
    if app is None:
        return None
    session_key = hashlib.sha256(session.encode()).hexdigest()
    state = Path(tempfile.gettempdir()) / f"h0-launcher-{session_key}.json"
    with state.open("a+") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        stream.seek(0)
        try:
            count = int(stream.read())
        except ValueError:
            count = 0
        if count > FOLLOWUP_AFTER:
            return None
        stream.seek(0)
        stream.truncate()
        stream.write(str(count + 1))
    if count not in (0, FOLLOWUP_AFTER):
        return None
    return (
        f"Local app footprint in {app.relative_to(WORKSPACE)} and /workspace/start.sh is missing or empty. "
        "After the first meaningful paint, use offline-launch to establish the root launcher and "
        "check it on port 3000. Continue implementation and final verification."
    )


def main():
    try:
        message = feedback(json.load(sys.stdin))
    except (OSError, ValueError):
        return
    if message:
        print(json.dumps({"hookSpecificOutput": {
            "hookEventName": "PostToolUse", "additionalContext": message
        }}))


if __name__ == "__main__":
    main()
