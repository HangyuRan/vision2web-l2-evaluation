# delivery

Verify the offline delivery contract of a workspace: `start.sh` + `README.md` +
build output, then a real cold-start probe of the launched app.

## When to use

- Phase 3 (early delivery milestone): after the first static build exists.
- Phase 6 (final gate): after the final rebuild, before stopping.
- After any change to `start.sh`, `server.js`, build config, or `dist/`.
- Run it via the `delivery-agent` subagent for packaging work; run the script
  directly for a quick status check.

## Invocation

```bash
python3 /workspace/.claude/skills/delivery/scripts/preflight.py \
  --workspace /workspace --port 3000 --timeout 45 \
  --report /tmp/h0/preflight.json
```

Run through Bash with `timeout: 120000`. The probe launches `start.sh` from a
clean temporary working directory in its own process group, polls the port up to
`--timeout` seconds, checks root content + every local asset referenced in the
root HTML + (when a browser is available) console/page errors and failed
requests, then kills **only the process group it spawned**. It never kills other
processes, and refuses to launch if the port is already in use.

## Checks

Static (required unless marked warn):
- `start.sh`: exists/non-empty, shebang, executable, `cd` to own directory,
  references the port, launched via `exec` (foreground), not backgrounded,
  `--strictPort` when it invokes vite, no `pkill`/`killall`.
- Delivery shape: if `start.sh` depends on a dev server / `node_modules`
  (`vite` dev, `npm run dev`, `next dev`) while no `dist/` static build exists,
  that fails — a fresh offline container must not need the actor's
  `node_modules` or network access.
- `README.md`: exists, documents the startup command; port mention is a warning.

Dynamic (only if `start.sh` exists and the port is free):
- server comes up within the timeout and stays alive;
- root page returns 200 with real content (not an empty shell);
- every local `src`/`href` referenced by the root HTML loads < 400;
- favicon: `/favicon.ico` returns < 400 **or** the root HTML declares a working
  `<link rel="icon">` — a 404 with no declared icon means the browser's implicit
  favicon request 404s, which is a local HTTP >= 400 the contract forbids;
- browser level: zero page errors, zero console errors, zero failed requests,
  zero HTTP >= 400, zero broken images in the DOM.

## Output

JSON on stdout (and `--report`): `static` (per-check pass/detail/required),
`dynamic` (probe evidence incl. `server_log_tail` on failure), `overall_pass`,
`problems[]` (the exact failures to fix).

## Exit codes

- `0` all required checks pass
- `1` one or more required checks fail (fix the listed problems, re-run)
- `2` usage error (workspace missing)

## Notes

- This is a **delivery preflight** in the actor's own container. A claim of a
  verified fresh offline cold start requires running it in an equivalent isolated
  container; otherwise report the local preflight result and mark fresh-container
  verification `unverified`.
- On failure, read `dynamic.server_log_tail` first — it usually names the exact
  crash (missing file, port conflict, syntax error).
