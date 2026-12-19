#!/usr/bin/env python3
"""Stop hook: block premature stopping before the delivery contract exists.

Rules (per the lifecycle contract):
- stop_hook_active true  -> silent exit 0 (never loop).
- start.sh present (non-empty) -> silent exit 0. A missing README.md alone must
  NEVER block Stop; README completeness is verified in the delivery workflow.
- otherwise -> concise reason on stderr, exit 2.
Fail-open: empty/malformed stdin or any unexpected error -> silent exit 0.
"""

import json
import os
import sys

WORKSPACE = os.environ.get("H0_WORKSPACE", "/workspace")


def read_stdin_json():
    """Return (parsed_ok, data). parsed_ok is False for empty/malformed stdin."""
    try:
        if sys.stdin is None or sys.stdin.isatty():
            return False, {}
        raw = sys.stdin.read()
        if not raw.strip():
            return False, {}
        data = json.loads(raw)
        if isinstance(data, dict):
            return True, data
        return False, {}
    except Exception:
        return False, {}


def start_sh_ready(ws):
    path = os.path.join(ws, "start.sh")
    try:
        return os.path.isfile(path) and os.path.getsize(path) > 0
    except OSError:
        return False


def main():
    ok, data = read_stdin_json()
    if not ok:
        return 0  # fail-open on empty/malformed stdin
    stop_hook_active = bool(data.get("stop_hook_active", False))
    if stop_hook_active:
        return 0
    if start_sh_ready(WORKSPACE):
        return 0
    sys.stderr.write(
        "Stop blocked: %s/start.sh is missing. The delivery contract requires "
        "start.sh (foreground, port 3000, offline) plus README.md. Rebuild the "
        "static bundle, package delivery per CLAUDE.md phases 3 and 6, and make "
        "the delivery preflight pass before stopping.\n" % WORKSPACE)
    return 2


if __name__ == "__main__":
    sys.exit(main())
