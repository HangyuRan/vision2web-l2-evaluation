#!/usr/bin/env python3
"""One-shot prototype overview + asset inventory for a frontend build task.

Generates, for each prototype image:
  * a full-page scaled overview (readable whole-page view),
  * up to --strips evenly spaced vertical strips at readable width,
and a full inventory of the local asset directory (name, size, format, pixel dims).

Prints a JSON report to stdout. Deterministic, offline, cwd-independent.

Exit codes: 0 = success, 1 = I/O or decode error, 2 = usage error.
"""

import argparse
import json
import os
import sys

ASSET_EXTS = {
    ".jpg": "jpeg", ".jpeg": "jpeg", ".png": "png", ".webp": "webp", ".gif": "gif",
    ".svg": "svg", ".avif": "avif", ".bmp": "bmp",
    ".woff": "font", ".woff2": "font", ".ttf": "font", ".otf": "font", ".eot": "font",
    ".mp4": "video", ".webm": "video", ".mov": "video",
    ".json": "data", ".txt": "data", ".css": "data", ".js": "data", ".mjs": "data",
}


def parse_args(argv):
    p = argparse.ArgumentParser(
        prog="overview.py",
        description="Generate scaled prototype overviews and a local asset inventory.",
    )
    p.add_argument("--prototypes", required=True,
                   help="Directory containing one screenshot per target page.")
    p.add_argument("--resources", required=True,
                   help="Directory containing the local static assets.")
    p.add_argument("--out", required=True,
                   help="Output directory for generated overview images and report.")
    p.add_argument("--max-width", type=int, default=1400,
                   help="Width in px for full-page overviews (default 1400).")
    p.add_argument("--strip-width", type=int, default=1600,
                   help="Width in px for detail strips (default 1600).")
    p.add_argument("--strips", type=int, default=3,
                   help="Number of vertical detail strips per prototype, 0-6 (default 3).")
    return p.parse_args(argv)


def image_info(path):
    """Return (width, height) or (None, None) for non-raster/undecodable files."""
    try:
        from PIL import Image
    except ImportError:
        return None, None
    try:
        with Image.open(path) as im:
            return im.size
    except Exception:
        return None, None


def build_overviews(proto_dir, out_dir, max_width, strip_width, n_strips):
    from PIL import Image

    overviews = []
    ov_dir = os.path.join(out_dir, "overviews")
    st_dir = os.path.join(out_dir, "strips")
    os.makedirs(ov_dir, exist_ok=True)
    os.makedirs(st_dir, exist_ok=True)

    names = sorted(n for n in os.listdir(proto_dir)
                   if os.path.isfile(os.path.join(proto_dir, n)))
    for name in names:
        src = os.path.join(proto_dir, name)
        stem = os.path.splitext(name)[0]
        w, h = image_info(src)
        if w is None:
            overviews.append({"file": name, "error": "unreadable image"})
            continue
        entry = {"file": name, "width": w, "height": h}
        ov_path = os.path.join(ov_dir, stem + ".png")
        scale = min(1.0, max_width / float(w))
        with Image.open(src) as im:
            im.convert("RGB").resize((int(w * scale), int(h * scale)),
                                     Image.LANCZOS).save(ov_path)
        entry["overview"] = ov_path
        if n_strips > 0 and h * scale > 900:
            paths = []
            with Image.open(src) as full:
                full = full.convert("RGB")
                step = h // n_strips
                for i in range(n_strips):
                    top = i * step
                    bot = h if i == n_strips - 1 else (i + 1) * step + min(step // 4, 200)
                    strip = full.crop((0, top, w, min(bot, h)))
                    sscale = min(1.0, strip_width / float(w))
                    spath = os.path.join(st_dir, "%s_part%d.png" % (stem, i + 1))
                    strip.resize((int(w * sscale), int((min(bot, h) - top) * sscale)),
                                 Image.LANCZOS).save(spath)
                    paths.append(spath)
            entry["strips"] = paths
        overviews.append(entry)
    return overviews


def build_inventory(res_dir):
    assets = []
    for root, dirs, files in os.walk(res_dir):
        dirs.sort()
        for fn in sorted(files):
            path = os.path.join(root, fn)
            rel = os.path.relpath(path, res_dir)
            ext = os.path.splitext(fn)[1].lower()
            kind = ASSET_EXTS.get(ext, "other")
            w, hh = image_info(path) if kind.startswith(("jpeg", "png", "webp",
                                                         "gif", "bmp", "avif")) else (None, None)
            item = {"path": rel, "kind": kind, "bytes": os.path.getsize(path)}
            if w is not None:
                item["width"], item["height"] = w, hh
            assets.append(item)
    return assets


def main(argv=None):
    args = parse_args(argv)
    for label, d in (("prototypes", args.prototypes), ("resources", args.resources)):
        if not os.path.isdir(d):
            sys.stderr.write("error: %s directory not found: %s\n" % (label, d))
            return 2
    try:
        os.makedirs(args.out, exist_ok=True)
        overviews = build_overviews(args.prototypes, args.out,
                                    args.max_width, args.strip_width, args.strips)
        assets = build_inventory(args.resources)
    except Exception as exc:  # noqa: BLE001 - report any I/O/decode failure
        sys.stderr.write("error: %s\n" % exc)
        return 1
    report = {
        "prototypes": overviews,
        "assets": assets,
        "counts": {
            "prototypes": len(overviews),
            "assets": len(assets),
            "asset_kinds": sorted(set(a["kind"] for a in assets)),
        },
        "out_dir": os.path.abspath(args.out),
    }
    json.dump(report, sys.stdout, indent=1)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
