# proto-audit

One-shot, deterministic inventory of the design inputs for a frontend build task.
Replaces ad-hoc image cropping loops: one command produces whole-page readable
overviews of every prototype plus a complete asset manifest.

## When to use

At the start of a task, immediately after reading `/workspace/prompt.txt`, before
writing any application source. This is a single pass — do not re-run it per section
and do not hand-crop prototype pixels for layout measurements.

## Invocation

```bash
python3 /workspace/.claude/skills/proto-audit/scripts/overview.py \
  --prototypes /workspace/prototypes \
  --resources /workspace/resources \
  --out /tmp/h0/proto-audit
```

Optional flags: `--max-width 1400` (overview width), `--strip-width 1600`,
`--strips 3` (vertical detail strips per prototype, 0 disables).

## Output

JSON on stdout:

- `prototypes[]`: per file — `file`, `width`, `height`, `overview` (full-page scaled
  PNG), `strips[]` (up to N readable vertical slices). `Read` each overview once; open
  a strip only when a specific region needs detail (at most one strip per region).
- `assets[]`: every file under the resources dir — `path` (relative), `kind`
  (jpeg/png/webp/svg/font/video/data/other), `bytes`, and pixel `width`/`height` for
  raster images.
- `counts`: totals and distinct asset kinds.

Generated images live under `--out` (`overviews/`, `strips/`).

## Exit codes

- `0` success (JSON on stdout)
- `1` I/O or image decode failure (reason on stderr)
- `2` usage error (missing/unknown flag, missing input directory)

## Notes

- Keep the asset `path` values verbatim: the app must reference resources by their
  original file names (copied unchanged into the app's public assets directory).
- Unreadable files are reported with `error` in their prototype entry; the run still
  exits `0` for the readable remainder.
