# site-verify

Deterministic functional and visual probe for a locally served frontend app.
One command verifies required routes (direct entry + reload), crawls same-origin
links, runs a declarative interaction spec, captures every defect class the
delivery contract forbids, and produces screenshots plus prototype side-by-side
comparisons for visual inspection.

## When to use

- Phase 5 of the workflow: after every rebuild, against the app served by
  `/workspace/start.sh` (probe `http://localhost:3000` — never a separate dev
  server for the delivery check).
- Phase 6 final gate: full re-probe of all routes and interactions.
- After any fix: re-run the affected routes/interactions, not just the one you touched.

## Invocation

```bash
python3 /workspace/.claude/skills/site-verify/scripts/probe.py \
  --base http://localhost:3000 \
  --routes / /events /newsletters /giving \
  --interactions /tmp/h0/interactions.json \
  --prototype-map /workspace/prototypes/home.jpg=/ \
                  /workspace/prototypes/events.jpg=/events \
  --screenshots /tmp/h0/shots \
  --report /tmp/h0/probe.json
```

Run this through Bash with `timeout: 600000` (a full multi-page probe takes a
couple of minutes).

### Interaction spec format

JSON list; each test: `{"name": str, "route": str, "steps": [...]}`. Step forms:

| step | meaning |
|---|---|
| `{"click": "<css selector>"}` | click first match |
| `{"click_text": "<visible text>"}` | click first element containing the text |
| `{"fill": "<selector>", "value": "..."}` | fill an input |
| `{"press": "<selector>", "key": "Enter"}` | press a key on an element |
| `{"wait_ms": 800}` | explicit settle wait |
| `{"expect_text": "<regex>"}` | page text must match (case-insensitive) |
| `{"expect_visible": "<selector>"}` | element becomes visible |
| `{"expect_gone": "<selector>"}` | element becomes hidden |
| `{"expect_count": "<selector>"}` | number of matches for the selector |

Every step accepts `"timeout_ms"` (default 8000). A test passes only if all steps
succeed and no pageerror/console-error/HTTP>=400 occurred during it.

## Output

JSON on stdout (and at `--report`):

- `summary`: counts — `routes_ok/routes`, `blank_pages`, `http_errors`,
  `pageerrors`, `console_errors`, `reqfailed`, `crawl_errors`, `interactions_passed/total`.
- `routes` / `crawled`: per route — status, title, h1, blank flag, reload_ok,
  screenshot path, and the four defect lists.
- `interactions`: per test — ok, failed_step, detail, failure screenshot.
- `comparisons`: per prototype — `comparison` path (left = prototype, right =
  rendered page, same height) for visual inspection via `Read`.

Screenshots: `route_<slug>.png` (full page), `it_<name>_fail.png`, `cmp_<proto>.png`.

## Exit codes

- `0` clean: every route ok, zero crawl errors, all interactions pass
- `1` defects found (read the report, fix, re-run)
- `2` usage or environment error (bad flags, unreachable base, no browser)

## Notes

- A `blank` route (near-empty body text) is a blocker: it usually means a broken
  JS bundle or wrong entry point, not a styling issue.
- `console_warnings` are counted, not failed: warnings alone do not block delivery,
  errors do.
- Crawl covers same-origin links seen on required routes (one level, `--crawl` cap).
  It finds dead pages the route list missed; it does not replace the route list
  derived independently from the spec and prototypes.
