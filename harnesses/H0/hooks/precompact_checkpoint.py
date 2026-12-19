#!/usr/bin/env python3
"""PreCompact hook: persist session-scoped state atomically under /tmp.

Captures, before context compaction: workspace path, deliverable presence,
source-file count, newest source mtime, and (when present and recent) the
latest delivery-preflight / site-verify report summaries. Written atomically
to <state_dir>/state_<session_id>.json and <state_dir>/state_latest.json.
Always silent, always exit 0 (fail-open on any error).
"""

import json
import os
import sys
import time

STATE_DIR = os.environ.get("H0_STATE_DIR", "/tmp/h0_harness")
H0_TMP = os.environ.get("H0_WORK_TMP", "/tmp/h0")
WALK_CAP = 5000
REPORT_MAX_AGE = 6 * 3600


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


def count_sources(ws):
    """Bounded walk: count source files, newest mtime, dist presence."""
    count = 0
    newest = 0.0
    dist = False
    skip = {"node_modules", ".git", ".claude", "dist", "build", "public"}
    for root, dirs, files in os.walk(ws):
        dirs[:] = [d for d in dirs if d not in skip][:40]
        for fn in files:
            count += 1
            if count > WALK_CAP:
                return count, newest, dist, True
            try:
                m = os.path.getsize(os.path.join(root, fn))
                t = os.path.getmtime(os.path.join(root, fn))
                if m > 0:
                    newest = max(newest, t)
            except OSError:
                pass
        if os.path.basename(root) == "dist":
            dist = True
    return count, newest, dist, False


def recent_report(name):
    path = os.path.join(H0_TMP, name)
    try:
        if not os.path.isfile(path):
            return None
        if time.time() - os.path.getmtime(path) > REPORT_MAX_AGE:
            return None
        with open(path) as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def main():
    data = read_stdin_json()
    ws = data.get("cwd")
    if not isinstance(ws, str) or not os.path.isdir(ws):
        ws = os.environ.get("H0_WORKSPACE", "/workspace")
    session_id = data.get("session_id")
    if not isinstance(session_id, str) or not session_id:
        session_id = "unknown"

    state = {
        "ts": time.time(),
        "session_id": session_id,
        "trigger": data.get("trigger", "unknown"),
        "workspace": ws,
        "start_sh_present": False,
        "readme_present": False,
        "source_files": 0,
        "newest_source_mtime": 0.0,
        "dist_present": False,
        "walk_truncated": False,
        "last_preflight": None,
        "last_probe": None,
    }
    try:
        start = os.path.join(ws, "start.sh")
        readme = os.path.join(ws, "README.md")
        state["start_sh_present"] = os.path.isfile(start) and os.path.getsize(start) > 0
        state["readme_present"] = os.path.isfile(readme) and os.path.getsize(readme) > 0
        n, newest, dist, truncated = count_sources(ws)
        state["source_files"] = n
        state["newest_source_mtime"] = newest
        state["dist_present"] = dist
        state["walk_truncated"] = truncated

        pf = recent_report("preflight.json")
        if pf is not None:
            state["last_preflight"] = {
                "overall_pass": pf.get("overall_pass"),
                "problems": (pf.get("problems") or [])[:5],
            }
        pr = recent_report("probe.json")
        if pr is not None:
            s = pr.get("summary") or {}
            state["last_probe"] = {k: s.get(k) for k in (
                "routes", "routes_ok", "http_errors", "pageerrors",
                "console_errors", "reqfailed", "interactions_passed",
                "interactions_total")}
    except Exception:
        pass  # fail-open: write what we have

    try:
        os.makedirs(STATE_DIR, exist_ok=True)
        payload = json.dumps(state)
        for name in ("state_%s.json" % session_id, "state_latest.json"):
            tmp = os.path.join(STATE_DIR, name + ".tmp")
            with open(tmp, "w") as f:
                f.write(payload)
            os.replace(tmp, os.path.join(STATE_DIR, name))
    except OSError:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
