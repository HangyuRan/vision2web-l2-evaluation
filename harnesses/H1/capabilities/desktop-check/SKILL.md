---
name: desktop-check
description: Verify a local frontend's offline startup, desktop routes, cross-page interactions, and runtime or asset errors in one browser run.
---

Save a JSON plan in /tmp. Give each scenario a unique name, a path, and a visible readiness target specific to that page. Each scenario starts with fresh browser state. Keep related navigation and persistence checks in the same scenario.

```json
[
  {"name":"home","path":"/","ready":{"role":"heading","name":"Welcome"},"full":true},
  {"name":"contact-flow","path":"/","steps":[
    {"do":"click","target":{"role":"link","name":"Contact"}},
    {"do":"url","path":"/contact"},
    {"do":"visible","target":{"role":"heading","name":"Contact us"}},
    {"do":"disabled","target":{"role":"button","name":"Submit"}},
    {"do":"fill","target":{"label":"Email"},"value":"visitor@example.org"},
    {"do":"click","target":{"role":"button","name":"Submit"}},
    {"do":"text","target":"[role=status]","value":"Thank you"}
  ]}
]
```

```bash
D=/workspace/.claude/skills/desktop-check/scripts/probe.py
python3 "$D" --plan /tmp/flows.json --out /tmp/desktop --launch
python3 "$D" --plan /tmp/flows.json --out /tmp/preview --url http://localhost:5173
```

| Step | Fields beyond `do` |
|---|---|
| `goto`, `url` | `path`, e.g. `/contact` or `/#/contact` for a hash router. Include query or hash to assert an exact value for it. |
| `reload` | None |
| `click`, `hover`, `visible`, `hidden`, `enabled`, `disabled`, `scroll` | `target` |
| `download` | Click `target` and verify a non-empty download. Optional exact `filename`. |
| `fill`, `text`, `value` | `target`, string `value`. Text uses contains. |
| `select` | `target`, option `label` or `value` |
| `check` | `target`, optional Boolean `value` (default true) |
| `press` | `target`, Playwright `key` |
| `count` | `target`, integer `value` |
| `attr` | `target`, attribute `name` and string `value` |
| `capture` | `name`, optional `full` |

Targets are CSS strings or objects with `css`, `role` and optional `name`, or `label`. Object targets accept zero-based `nth`. Role names and labels match exactly unless `exact:false`. Use roles and labels for user paths and CSS for state assertions. Add captures after changes and scroll to lazy media before lower-page inspection.

Use `--only NAME` (repeatable) to rerun scenarios from the same plan. `goto` opens a path directly and `url` asserts the current destination after an action. Follow a URL assertion with a page-specific check. For tabs, searches, and pagination, assert the expected selected state and changed panel, result card, or list content.

The 1920×1080 run writes a viewport capture per scenario, or full-page with `full:true`, plus intermediate captures and report.json. The report includes final URLs, the completed step count, first failure per scenario, runtime diagnostics, and browser requests blocked outside the supplied origin. A failed scenario exits the command nonzero after all scenarios run. Console-only errors and pending images are reported for review. Port 3000 must be free in launcher mode, which calls Bash on root start.sh, saves server.log, and cleans up its server group. Use foreground launchers and local browser resources. Browser request filtering approximates offline behavior in a connected container. It does not isolate server networking. If Playwright's Chromium lives at another installed path, pass `--chromium /path/to/chromium`. A generic paint fallback is a smoke check. Use scenario assertions to establish real correctness.
