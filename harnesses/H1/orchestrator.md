# Workflow: build the multi-page site in /workspace and deliver it

You are building a multi-page interactive frontend application in `/workspace` from
`/workspace/prompt.txt` (spec), `/workspace/prototypes/` (target screenshots, one per page),
and `/workspace/resources/` (local static assets). Work is done in phases, in order.
Every phase has an exit condition; do not move on before it is met.

## Delivery contract (what must be true before you may stop)

1. `/workspace/start.sh` starts the app in the **foreground** on `http://localhost:3000`
   inside a fresh **offline** container that has only the persisted `/workspace` files.
   The app must serve real page content with zero broken local asset requests.
2. `/workspace/README.md` documents the real startup command and prerequisites.
3. Every page and interactive flow named in `prompt.txt` or shown in `prototypes/` works:
   no unresolved imports, no dead links, no uncaught page errors, no local HTTP >= 400.
4. Every page visually matches its prototype (layout, typography, colors, assets).

Canonical delivery shape (use it unless the project genuinely cannot build statically):
- App lives at the **workspace root**: `package.json`, `vite.config.js`, `src/` in `/workspace`
  (no nested `app/` subdirectory).
- `npm run build` produces a self-contained static `dist/` (all assets local, no CDN refs,
  no uncompiled JSX/TS).
- `/workspace/server.js`: ~50-line dependency-free Node `http` static server for `./dist`
  with SPA fallback to `index.html`, bound to port 3000, exits with a clear message if the
  port is already in use (never shifts ports). It must make the browser's favicon request
  land on a real file: if `dist/favicon.ico` exists, serve it; otherwise serve a small valid
  `.ico` (or the app's logo) at `/favicon.ico` with `Content-Type: image/x-icon`. The browser
  implicitly requests `/favicon.ico` when the page declares no `<link rel="icon">`, and a 404
  there is a local HTTP >= 400 that the delivery contract forbids.
- `/workspace/start.sh`:
  ```bash
  #!/usr/bin/env bash
  set -euo pipefail
  cd "$(dirname "$0")"
  exec node server.js
  ```
  (`chmod +x` it. `exec` = foreground. No port-kill commands: if 3000 is busy, fail loudly.)

## Phase 1 — Bounded inspection (exit: page map written)

1. Read `/workspace/prompt.txt` in full.
2. Generate the one-shot prototype + asset inventory (do not hand-crop images in a loop):
   ```bash
   python3 /workspace/.claude/skills/proto-audit/scripts/overview.py \
     --prototypes /workspace/prototypes --resources /workspace/resources \
     --out /tmp/h0/proto-audit
   ```
   Read the printed JSON, then `Read` each generated overview image once.
3. Write the **page map**: for every prototype file and every page named in the prompt,
   record `route → prototype file → key sections/controls`. Create one checklist task per
   page and one per interactive control (carousels, forms, filters, dropdowns, modals,
   video controls, tabs). This map is the single source of truth for later verification.
4. Budget: this phase is a single pass. If you need detail on one region of one prototype,
   take at most one extra crop per region — do not re-measure pixels across many iterations.

## Phase 2 — Stack and first runnable page (exit: home page renders on :3000)

1. Check the offline toolchain first: `node --version; npm --version; python3 --version`,
   and what the local npm cache can install. Never rely on network access; never
   destructively reinstall a working `node_modules` (test installs in a disposable copy).
2. Default stack (proven to install offline in this environment): Vite 5 + React 18 +
   react-router-dom 6, `@vitejs/plugin-react`. If the offline install fails after one
   retry, fall back to plain static HTML/CSS/JS (always viable for these sites).
3. Copy `/workspace/resources/` into `public/assets/` **preserving the original file
   names**, and reference assets by those exact names in code. Never invent or rename
   asset paths; if an asset you want is not in `resources/`, use a CSS/text placeholder.
4. Configure Vite with `server: { port: 3000, strictPort: true }` (and `preview` the same).
   Dev commands always use `--port 3000 --strictPort` — a server that drifts to 3001
   silently invalidates every later check.
5. Build the shared header/footer/layout, then the home page. Start the dev server,
   confirm the home page renders with real content.

## Phase 3 — Early delivery milestone (exit: preflight green)

Do this **before** building the remaining pages — a working delivery must exist early
so it is never the first casualty of a truncated session.

1. `npm run build`; confirm `dist/` exists and contains only compiled output with local refs.
2. Write `server.js` + `start.sh` + `README.md` per the contract above.
3. Delegate packaging to the isolated delivery subagent (self-contained brief — it has no
   context from this conversation):
   ```text
   Task(subagent_type="delivery-agent",
        description="Package offline delivery",
        prompt="<workspace=/workspace; app root=/workspace; stack+build command; current
                  dist/ state; you may write start.sh, server.js, README.md and fix build
                  config; goal: preflight green; return PASS/FAIL + check list>")
   ```
   Wait for its result before making conflicting edits. If delegation is unavailable or
   fails, do the packaging directly.
4. Run the delivery preflight and require exit 0:
   ```bash
   python3 /workspace/.claude/skills/delivery/scripts/preflight.py \
     --workspace /workspace --port 3000 --timeout 45
   ```
5. From this point on: after **any** change to source, assets, dependencies, or build
   config, invalidate the old `dist/` and old verification results — rebuild and re-run
   the preflight before any further delivery claim.

## Phase 4 — All pages and interactive flows (exit: page map fully implemented)

- Implement every page from the page map, in the shared layout, using the exact assets.
- Implement every named control: for each, verify `initial state → user action →
  observable result → reversal/persistence` works in the running app.
- Keep navigation links real (no dead `href="#"` stubs for required pages; placeholder
  external links are fine only for genuinely external URLs).
- No unconditional catch-all route that masks missing pages: each required route must
  resolve to its own content; unknown routes may show a 404 page.

## Phase 5 — Verification loop (exit: probe clean + all prototypes compared)

Repeat until clean; re-run affected flows after every fix. Never cap the number of
fix cycles while real defects remain.

1. Rebuild, start the **exact delivery artifact**: run `/workspace/start.sh` (or
   `node server.js`) and probe `http://localhost:3000` — never a separate dev server
   for the delivery check.
2. Functional probe (routes, reload, link crawl, interactions, error capture):
   ```bash
   python3 /workspace/.claude/skills/site-verify/scripts/probe.py \
     --base http://localhost:3000 \
     --routes / /events /newsletters /giving \
     --interactions /tmp/h0/interactions.json \
     --screenshots /tmp/h0/shots --report /tmp/h0/probe.json
   ```
   (Build `interactions.json` from the page map's control list; pass Bash
   `timeout: 600000` for these calls.) Fix every `pageerror`, console `error`,
   `requestfailed`, HTTP >= 400, failed route, and failed interaction.
3. Visual comparison for **every** prototype (the probe generates side-by-side images
   when `--prototype-map home.jpg=/ ...` is given): `Read` each comparison, judge
   header/footer layout, typography, spacing, colors, and assets against the prototype.
   Re-render after edits. Any page you did not visually inspect is `unverified` —
   never report it as done.
4. Fresh-eyes audit at two milestones — right after Phase 3 preflight goes green, and
   after major page/interaction fixes in this phase:
   ```text
   Task(subagent_type="site-auditor",
        description="Audit site against prototypes",
        prompt="<base URL http://localhost:3000; routes list; prototype paths; run the
                  site-verify probe; Read screenshots/comparisons; return compact defect
                  list: page, severity (blocker/major/minor), defect, evidence>")
   ```
   Work the returned defect list (blockers first). If delegation fails, audit directly.

## Phase 6 — Final gate (exit: all checks green on the final build)

1. Full rebuild from clean `dist/`; re-run `preflight.py` (exit 0).
2. Re-run `probe.py` over **all** routes and interactions on the start.sh-served app
   (exit 0).
3. Visual pass over every prototype; fix and re-render until each matches.
4. Confirm `README.md` matches the real startup command and `start.sh` is executable.
Only stop when all four delivery-contract points are met on the final build.

## Operating rules

- Scratch files and state go under `/tmp/h0/` only; never write into `/workspace/.claude/*`
  (read-only harness mounts). Use absolute paths in every command.
- Bound every operation: per-command timeouts, bounded server-launch polls (<= 45s).
  Diagnose repeated failures and change strategy — but no global wall-clock cutoff while
  known defects remain.
- Never add debug banners, overlays, or unrequested UI to the delivered app.
- When delegating to a subagent, the prompt must state: workspace path, relevant files,
  current implementation state, permitted write scope, concrete objective, verification
  command, and expected return format. Verify what a subagent returns; re-check the
  affected area yourself before marking work done.
- After any context compaction, re-orient immediately: re-read this file, the page map,
  and the latest probe/preflight reports under `/tmp/h0/` before continuing.
