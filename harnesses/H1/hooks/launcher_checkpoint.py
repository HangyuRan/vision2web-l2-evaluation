#!/usr/bin/env python3
"""Prompt for the required root launcher during implementation and at Stop."""
import fcntl
import hashlib
import json
from pathlib import Path
import shlex
import sys
import tempfile


WORKSPACE = Path("/workspace")
IGNORED = {"node_modules", "resources", "prototypes", "assets", "public", "dist", "build"}
FOLLOWUP_AFTER = 16
WRITER = "python3 /workspace/.claude/skills/offline-launch/scripts/launcher.py"


def app_roots(root):
    yield root
    for child in sorted(root.iterdir()):
        if not child.name.startswith(".") and child.name not in IGNORED and child.is_dir():
            yield child


def find_app(root):
    for app in app_roots(root):
        if (app / "index.html").is_file() and (app / "node_modules/vite/bin/vite.js").is_file():
            return app, True
        if (app / "dist/index.html").is_file():
            return app, False
        if app == root and (app / "index.html").is_file() and not (app / "package.json").exists():
            return app, False
    return None


def take_checkpoint(session, event):
    key = hashlib.sha256(session.encode()).hexdigest()
    path = Path(tempfile.gettempdir()) / f"h-launcher-{event}-{key}"
    limit = 0 if event == "Stop" else FOLLOWUP_AFTER
    with path.open("a+") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        stream.seek(0)
        try:
            count = int(stream.read())
        except ValueError:
            count = 0
        if count > limit:
            return False
        stream.seek(0)
        stream.truncate()
        stream.write(str(count + 1))
    return count in (0, limit)


def feedback(event, root=WORKSPACE):
    if not isinstance(event, dict):
        return None
    name = event.get("hook_event_name")
    session = event.get("session_id")
    if name not in ("PostToolUse", "Stop") or not isinstance(session, str) or not session:
        return None
    if name == "Stop" and event.get("stop_hook_active"):
        return None
    launcher = root / "start.sh"
    if launcher.is_file() and launcher.stat().st_size:
        return None
    app = find_app(root)
    if name == "PostToolUse" and app is None:
        return None
    if not take_checkpoint(session, name):
        return None

    if launcher.is_dir():
        return f"{launcher} is a directory. Move it aside, create the root launcher, and verify paint on port 3000."
    missing = f"{launcher} is missing or empty."
    if app is None:
        return (f"{missing} Finish the entry page and local dependencies, then create the root "
                "launcher and verify meaningful browser paint using it on port 3000.")
    project, local_vite = app
    relative = shlex.quote(str(project.relative_to(root)))
    if local_vite:
        replace = " --replace" if launcher.is_file() else ""
        return (f"{missing} Create the launcher with `{WRITER} --app {relative}{replace}`. "
                "Use it on port 3000 and verify meaningful browser paint.")
    return (f"{missing} An HTML entry exists in {relative}. Use offline-launch with the local "
            "server command and verify meaningful browser paint on port 3000.")


def main():
    try:
        event = json.load(sys.stdin)
        message = feedback(event)
    except (OSError, ValueError):
        return 0
    if not message:
        return 0
    if event["hook_event_name"] == "Stop":
        print(message, file=sys.stderr)
        return 2
    print(json.dumps({"hookSpecificOutput": {
        "hookEventName": "PostToolUse", "additionalContext": message
    }}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
