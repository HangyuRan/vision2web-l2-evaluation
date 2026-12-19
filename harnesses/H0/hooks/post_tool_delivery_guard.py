#!/usr/bin/env python3
"""PostToolUse hook: cooldown-throttled delivery reminder.

After Write/Edit/Bash, if the workspace contains application source but the
delivery artifacts (start.sh / README.md) are still missing, inject one concise
reminder (valid hookSpecificOutput JSON). Silent in every other case.
Gated to Write/Edit on app-source files so it cannot ping the delivery agent
while it packages start.sh/server.js/README, and never triggers for Bash.
Fail-open: empty/malformed stdin or any error -> silent exit 0.
"""

import json
import os
import sys
import time

WORKSPACE = os.environ.get("H0_WORKSPACE", "/workspace")
STATE_DIR = os.environ.get("H0_STATE_DIR", "/tmp/h0_harness")
COOLDOWN_SECONDS = 180
EXCLUDED_BASENAMES = {"start.sh", "server.js", "README.md", "package-lock.json"}


def read_stdin_json():
    try:
        if sys.stdin is None or sys.stdin.isatty():
            return {}
        raw = sys.stdin.read()
        if not raw.strip():
            return {}
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def app_source_exists(ws):
    try:
        if not os.path.isdir(ws):
            return False
        return os.path.isfile(os.path.join(ws, "package.json")) or \
            os.path.isfile(os.path.join(ws, "index.html")) or \
            os.path.isdir(os.path.join(ws, "src"))
    except OSError:
        return False


def artifact_state(ws):
    start = os.path.join(ws, "start.sh")
    readme = os.path.join(ws, "README.md")

    def present(p):
        try:
            return os.path.isfile(p) and os.path.getsize(p) > 0
        except OSError:
            return False

    return present(start), present(readme)


def on_app_source_file(tool_input):
    if not isinstance(tool_input, dict):
        return False
    fp = tool_input.get("file_path")
    if not isinstance(fp, str) or not fp.startswith(WORKSPACE + "/"):
        return False
    if os.path.basename(fp) in EXCLUDED_BASENAMES:
        return False
    if WORKSPACE + "/.claude/" in fp:
        return False
    return True


def main():
    data = read_stdin_json()
    tool_name = data.get("tool_name")
    if tool_name not in ("Write", "Edit"):
        return 0
    if not on_app_source_file(data.get("tool_input")):
        return 0
    if not app_source_exists(WORKSPACE):
        return 0
    has_start, has_readme = artifact_state(WORKSPACE)
    if has_start and has_readme:
        return 0
    missing = [n for n, ok in (("start.sh", has_start), ("README.md", has_readme)) if not ok]
    sig = "+".join(missing)

    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        state_path = os.path.join(STATE_DIR, "delivery_guard.json")
        state = {}
        if os.path.isfile(state_path):
            with open(state_path) as f:
                loaded = json.load(f)
            if isinstance(loaded, dict):
                state = loaded
        now = time.time()
        last_ts = state.get("ts", 0)
        if state.get("sig") == sig and now - last_ts < COOLDOWN_SECONDS:
            return 0
        tmp = state_path + ".tmp"
        with open(tmp, "w") as f:
            json.dump({"sig": sig, "ts": now}, f)
        os.replace(tmp, state_path)
    except OSError:
        return 0

    reminder = ("Delivery incomplete: %s has app source but is missing %s. Per "
                "CLAUDE.md phase 3, package the static build now (start.sh + "
                "README.md) and run the delivery preflight - main thread: delegate "
                "to the delivery-agent subagent; if you are the delivery agent, "
                "finish packaging directly.") % (WORKSPACE, " and ".join(missing))
    sys.stdout.write(json.dumps({
        "hookSpecificOutput": {
            "hookEventName": "PostToolUse",
            "additionalContext": reminder,
        }
    }) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
