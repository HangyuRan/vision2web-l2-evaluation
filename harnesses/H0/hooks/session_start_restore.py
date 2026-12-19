#!/usr/bin/env python3
"""SessionStart hook (matcher: compact): restore pre-compaction state as text.

Prints a non-empty plain-text summary of the checkpoint written by
precompact_checkpoint.py, with stale/missing fields marked explicitly.
If no fresh state exists, prints a non-empty unknown-state reminder so the
agent re-orients instead of silently resuming from nothing. Always exit 0.
"""

import json
import os
import sys
import time

STATE_DIR = os.environ.get("H0_STATE_DIR", "/tmp/h0_harness")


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


def load_state(session_id):
    candidates = []
    if isinstance(session_id, str) and session_id:
        candidates.append(os.path.join(STATE_DIR, "state_%s.json" % session_id))
    candidates.append(os.path.join(STATE_DIR, "state_latest.json"))
    for path in candidates:
        try:
            if not os.path.isfile(path):
                continue
            with open(path) as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data, os.path.getmtime(path)
        except Exception:
            continue
    return None, None


def main():
    ok, data = read_stdin_json()
    if not ok:
        return 0  # fail-open on empty/malformed stdin
    if data.get("source") != "compact":
        return 0  # defensive: only act on compaction restores

    state, mtime = load_state(data.get("session_id"))
    if state is None:
        sys.stdout.write(
            "Context was compacted; no checkpoint state found (state: unknown). "
            "Re-orient before continuing: read /workspace/CLAUDE.md, rebuild the "
            "page map from /workspace/prompt.txt and /workspace/prototypes/, check "
            "/tmp/h0/ for the latest probe/preflight reports, then resume from the "
            "last verified phase.\n")
        return 0

    now = time.time()
    age_min = int((now - mtime) / 60) if mtime else -1
    ws = state.get("workspace") or "unknown"
    lines = [
        "Context restored from pre-compaction checkpoint (age %s min; workspace %s):"
        % ("unknown" if age_min < 0 else age_min, ws),
        "  deliverables at checkpoint: start.sh=%s README=%s dist=%s"
        % (state.get("start_sh_present", "unknown"),
           state.get("readme_present", "unknown"),
           state.get("dist_present", "unknown")),
        "  source files: %s (newest mtime: %s)"
        % (state.get("source_files", "unknown"),
           time.strftime("%H:%M", time.localtime(state["newest_source_mtime"]))
           if state.get("newest_source_mtime") else "unknown"),
    ]
    # freshness: re-check deliverables against the live filesystem
    try:
        if os.path.isdir(ws):
            start_now = os.path.isfile(os.path.join(ws, "start.sh")) \
                and os.path.getsize(os.path.join(ws, "start.sh")) > 0
            if state.get("start_sh_present") != start_now:
                lines.append("  STALE: start.sh presence changed since checkpoint "
                             "(now %s)" % start_now)
        else:
            lines.append("  STALE: checkpoint workspace %s no longer exists" % ws)
    except OSError:
        lines.append("  STALE: could not re-check workspace state (unknown)")
    pf = state.get("last_preflight")
    if pf is not None:
        lines.append("  last preflight: %s %s"
                     % ("PASS" if pf.get("overall_pass") else "FAIL",
                        "(%d problems)" % len(pf.get("problems") or [])
                        if not pf.get("overall_pass") else ""))
    pr = state.get("last_probe")
    if pr is not None:
        lines.append("  last probe: routes_ok=%s/%s http_errors=%s pageerrors=%s "
                     "console_errors=%s reqfailed=%s interactions=%s/%s"
                     % (pr.get("routes_ok", "unknown"), pr.get("routes", "unknown"),
                        pr.get("http_errors", "unknown"),
                        pr.get("pageerrors", "unknown"),
                        pr.get("console_errors", "unknown"),
                        pr.get("reqfailed", "unknown"),
                        pr.get("interactions_passed", "unknown"),
                        pr.get("interactions_total", "unknown")))
    lines.append("Resume per CLAUDE.md from the last verified phase; re-run "
                 "verification after any source change (old results are "
                 "invalidated by edits).")
    sys.stdout.write("\n".join(lines) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
