---
name: visual-assets
description: Inspect tall desktop references, locate supplied source artwork, and compare matching reference and browser regions.
---

Use raster inputs and keep output in /tmp. These commands work from any directory.

```bash
V=/workspace/.claude/skills/visual-assets/scripts/visual.py
python3 "$V" catalog /workspace/prototypes --out /tmp/prototype-index
python3 "$V" catalog /workspace/resources --filter 'hero|banner' --min-width 800 --limit 24 --out /tmp/hero-index
python3 "$V" match /workspace/resources --reference /workspace/prototypes/home.jpg --box 80 140 1500 440 --out /tmp/artwork
python3 "$V" compare /workspace/prototypes/home.jpg /tmp/desktop/home.png --out /tmp/home-compare.jpg
```

- Catalog writes numbered thumbnails and an index of filtered paths and oriented dimensions. Add `--top 1080` for top-of-page views and `--offset 24` to page a 24-item sheet. Search other asset types by filename.
- Match ranks low-resolution color and edge similarity under several crops. Supply the reference's pixel coordinates for a region containing the artwork. Inspect the sheet before choosing a candidate. Lower distance indicates closer similarity; small distances have no universal threshold.
- Compare places equal-width reference and browser crops side by side. Use `--ref-y` and `--actual-y` with full-page captures for lower sections. Inspect geometry, typography, and art directly.

Raster matching cannot identify arbitrary composites, text-heavy overlays, SVGs, or video. Use the source files themselves in the application.
