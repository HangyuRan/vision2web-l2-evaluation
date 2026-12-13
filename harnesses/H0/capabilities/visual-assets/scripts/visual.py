#!/usr/bin/env python3
"""Create indexed image sheets, rank likely source art, and pair desktop crops."""
import argparse
import json
from pathlib import Path
import re
import sys

import numpy as np
from PIL import Image, ImageDraw, ImageOps

RASTER = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tif", ".tiff", ".avif", ".ico"}


def read_image(path):
    with Image.open(path) as source:
        rgba = ImageOps.exif_transpose(source).convert("RGBA")
    background = Image.new("RGBA", rgba.size, "white")
    background.alpha_composite(rgba)
    return background.convert("RGB")


def files(root, pattern):
    if not root.is_dir():
        raise ValueError(f"directory not found: {root}")
    needle = re.compile(pattern, re.IGNORECASE)
    return sorted(path for path in root.rglob("*") if path.suffix.lower() in RASTER
                  and path.is_file() and needle.search(path.relative_to(root).as_posix()))


def indexed_sheet(items, destination):
    columns = min(4, len(items))
    width, height = 300, 210
    rows = (len(items) + columns - 1) // columns
    sheet = Image.new("RGB", (width * columns, height * rows), "#e5e8eb")
    draw = ImageDraw.Draw(sheet)
    for index, (label, image) in enumerate(items):
        thumb = ImageOps.contain(image, (width - 12, height - 32))
        x, y = (index % columns) * width, (index // columns) * height
        sheet.paste(thumb, (x + (width - thumb.width) // 2, y + 4))
        draw.text((x + 6, y + height - 20), label[:45], fill="#181818")
    sheet.save(destination)


def catalog(args):
    entries = []
    skipped = 0
    for path in files(args.root, args.filter):
        try:
            with Image.open(path) as source:
                width, height = source.size
                if source.getexif().get(274) in (5, 6, 7, 8):
                    width, height = height, width
        except (OSError, ValueError, Image.DecompressionBombError):
            skipped += 1
            continue
        if width >= args.min_width and height >= args.min_height:
            entries.append({"path": path.relative_to(args.root).as_posix(), "size": [width, height]})
    selected = entries[args.offset:args.offset + args.limit]
    tiles = []
    for index, entry in enumerate(selected, args.offset + 1):
        try:
            image = read_image(args.root / entry["path"])
            if args.top:
                image = image.crop((0, 0, image.width, min(image.height, args.top)))
        except (OSError, ValueError, Image.DecompressionBombError):
            skipped += 1
            continue
        tiles.append((f'{index} {Path(entry["path"]).name}', image))
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "index.json").write_text(json.dumps(entries, ensure_ascii=False, indent=2))
    sheet = args.out / f"sheet-{args.offset}.jpg"
    if tiles:
        indexed_sheet(tiles, sheet)
    elif sheet.exists():
        sheet.unlink()
    return {"total": len(entries), "shown": len(tiles), "offset": args.offset,
            "skipped": skipped, "sheet": str(sheet) if tiles else None, "index": str(args.out / "index.json")}


def thumbnail(image):
    return np.asarray(image.resize((36, 24), Image.Resampling.LANCZOS), dtype=np.float32)


def match(args):
    prototype = read_image(args.reference)
    x, y, width, height = args.box
    if x < 0 or y < 0 or width < 1 or height < 1 or x + width > prototype.width or y + height > prototype.height:
        raise ValueError("--box must fit the reference image")
    target = prototype.crop((x, y, x + width, y + height))
    needle = thumbnail(target)
    target_edges = np.diff(needle.mean(axis=2), axis=1)
    results = []
    skipped = 0
    for path in files(args.root, args.filter):
        try:
            with Image.open(path) as source:
                if max(source.size) < args.min_size:
                    continue
            image = read_image(path)
            image.thumbnail((640, 640))
            scaled_width = max(36, round(48 * width / height))
            if scaled_width > 720:
                scaled_width = 720
            crop_size = (scaled_width, max(24, min(480, round(scaled_width * height / width))))
            crops = [image]
            for center in ((.5, .5), (0, 0), (1, 1)):
                crops.append(ImageOps.fit(image, crop_size, centering=center))
            best = float("inf")
            for candidate in crops:
                sample = thumbnail(candidate)
                delta = np.abs(sample - needle).mean()
                edges = np.abs(np.diff(sample.mean(axis=2), axis=1) - target_edges).mean()
                best = min(best, float(delta + 1.5 * edges))
            results.append((best, path))
        except (OSError, ValueError, Image.DecompressionBombError):
            skipped += 1
    args.out.mkdir(parents=True, exist_ok=True)
    top = sorted(results)[:args.limit]
    tiles = [("Reference crop", target)]
    tiles.extend((f"{i} {p.name}", read_image(p)) for i, (_, p) in enumerate(top, 1))
    sheet = args.out / "matches.jpg"
    indexed_sheet(tiles, sheet)
    return {"scanned": len(results), "skipped": skipped, "sheet": str(sheet),
            "matches": [{"rank": i, "path": path.relative_to(args.root).as_posix(), "distance": round(score, 2)}
                        for i, (score, path) in enumerate(top, 1)]}


def compare(args):
    images = [read_image(args.reference), read_image(args.actual)]
    tops = [args.ref_y, args.actual_y]
    crops = []
    for image, top in zip(images, tops):
        if not 0 <= top < image.height:
            raise ValueError("comparison origin is outside the image")
        crop = image.crop((0, top, image.width, min(image.height, top + args.height)))
        display = (args.width, max(1, round(crop.height * args.width / crop.width)))
        crops.append(crop.resize(display, Image.Resampling.LANCZOS))
    gap = 12
    panel = Image.new("RGB", (args.width * 2 + gap, max(image.height for image in crops) + 24), "#e5e8eb")
    draw = ImageDraw.Draw(panel)
    for index, label in enumerate(("Reference", "Browser")):
        x = index * (args.width + gap)
        draw.text((x + 4, 6), f"{label}  y={tops[index]}", fill="#181818")
        panel.paste(crops[index], (x, 24))
    args.out.parent.mkdir(parents=True, exist_ok=True)
    panel.save(args.out)
    return {"comparison": str(args.out), "source_sizes": [image.size for image in images]}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="mode", required=True)
    for mode in ("catalog", "match"):
        command = commands.add_parser(mode)
        command.add_argument("root", type=Path)
        command.add_argument("--filter", default=".", help="case-insensitive regex on relative paths")
        command.add_argument("--out", required=True, type=Path)
        command.add_argument("--limit", type=int, default=32 if mode == "catalog" else 8)
        if mode == "catalog":
            command.add_argument("--offset", type=int, default=0)
            command.add_argument("--min-width", type=int, default=1)
            command.add_argument("--min-height", type=int, default=1)
            command.add_argument("--top", type=int, default=0, help="only thumbnail the first N rows")
        else:
            command.add_argument("--reference", required=True, type=Path)
            command.add_argument("--box", type=int, nargs=4, required=True, metavar=("X", "Y", "W", "H"))
            command.add_argument("--min-size", type=int, default=64, help="minimum longer candidate side")
    command = commands.add_parser("compare")
    command.add_argument("reference", type=Path)
    command.add_argument("actual", type=Path)
    command.add_argument("--out", required=True, type=Path)
    command.add_argument("--ref-y", type=int, default=0)
    command.add_argument("--actual-y", type=int, default=0)
    command.add_argument("--height", type=int, default=1080)
    command.add_argument("--width", type=int, default=720, help="output width per image")
    args = parser.parse_args()
    try:
        if args.mode != "compare" and not 1 <= args.limit <= 64:
            raise ValueError("--limit must be between 1 and 64")
        if args.mode == "catalog" and min(args.offset, args.top, args.min_width, args.min_height) < 0:
            raise ValueError("catalog bounds must be nonnegative")
        if args.mode == "compare" and (args.height < 1 or not 1 <= args.width <= 1920):
            raise ValueError("comparison height and width are out of range")
        print(json.dumps({"catalog": catalog, "match": match, "compare": compare}[args.mode](args)))
    except (OSError, ValueError, re.error, Image.DecompressionBombError) as exc:
        print(f"visual-assets: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
