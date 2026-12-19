# site-verify

Deterministic functional and visual probe for a locally served frontend app.
One command verifies required routes (direct entry + reload), crawls same-origin
links, runs a declarative interaction spec, runs an automatic per-route
interaction smoke test, captures every defect class the delivery contract
forbids, and produces screenshots plus prototype side-by-side comparisons for
visual inspection.

Benign in-flight request cancellations (an SPA route change or a carousel
swapping out a still-loading image) are classified as `req_aborted` and do **not**
fail the probe — only real failures (`reqfailed`) and real HTTP/console/page
errors do.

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

### Automatic interaction smoke test

On top of the spec, the probe smoke-tests interactivity for free: on each
required route it clicks (or, for a `<select>`: changes) up to `--auto-click-cap`
(default 10) visible interactive controls — `button`, `[role=tab]`,
`[role=button]`, checkboxes, radios, `select`, `summary` — skipping disabled and
`type=submit` controls and de-duplicating identical ones (e.g. a row of carousel
dots). A control that navigates away is handled: the probe returns to the route
and resets the error baseline so the navigation is not blamed on the click.

Gating: a route's sweep entry is `ok` only if no clicked control produced a
**hard defect** (a new page error or an HTTP>=400). Console-only fallout (for
example a `net::ERR_INCOMPLETE_CHUNKED_ENCODING` from a cancelled in-flight load)
is reported in `consoles` but is **non-fatal**. The sweep gates the exit code via
`summary.auto_clicks_failed` (count of routes with a hard sweep error). Disable
it with `--no-auto-clicks`; tune the per-route cap with `--auto-click-cap`.

## Output

JSON on stdout (and at `--report`):

- `summary`: counts — `routes_ok/routes`, `blank_pages`, `http_errors`,
  `pageerrors`, `console_errors`, `reqfailed`, `req_aborted`, `crawl_errors`,
  `interactions_passed/total`, `auto_clicks_total`, `auto_clicks_failed`.
- `routes` / `crawled`: per route — status, title, h1, blank flag, reload_ok,
  screenshot path, and the defect lists (`pageerrors`, `console_errors`,
  `reqfailed`, `req_aborted`, `http_errors`). `req_aborted` is informational and
  does not affect `ok`.
- `interactions`: per test — ok, failed_step, detail, failure screenshot.
- `auto_interactions`: per route — `tested`, `errors` (hard defects; gate the
  exit code), `consoles` (non-fatal), `navigations`, `skipped`, `ok`.
- `comparisons`: per prototype — `comparison` path (left = prototype, right =
  rendered page, same height) for visual inspection via `Read`.

Screenshots: `route_<slug>.png` (full page), `it_<name>_fail.png`, `cmp_<proto>.png`.

## Exit codes

- `0` clean: every route ok, zero crawl errors, all spec interactions pass, and
  the automatic sweep produced no hard errors (`auto_clicks_failed` = 0)
- `1` defects found (read the report, fix, re-run)
- `2` usage or environment error (bad flags, unreachable base, no browser)

## Notes

- A `blank` route (near-empty body text) is a blocker: it usually means a broken
  JS bundle or wrong entry point, not a styling issue.
- `req_aborted` (request-failures whose errorText is `ERR_ABORTED` or
  `ERR_INCOMPLETE_CHUNKED_ENCODING`) are deliberate cancellations of in-flight
  loads during normal SPA behavior; they are recorded but never fail a route.
  A real failure shows up in `reqfailed`.
- `console_warnings` are counted, not failed: warnings alone do not block delivery,
  errors do.
- Crawl covers same-origin links seen on required routes (one level, `--crawl` cap).
  It finds dead pages the route list missed; it does not replace the route list
  derived independently from the spec and prototypes.
