#!/usr/bin/env python3
# Copyright 2026 Creative Stack Contributors
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Parse Editorial Review Studio `review_feedback.json` into actionable agent tasks.

Reads `review_feedback.json`, validates its structure, prints a clean grouped
action plan (`video`, `audio`, `image`, `text`), and optionally extracts exact
paused video frames (`--extract-frames`) with drawn red callout boxes so the
agent can visually inspect every area the user marked up.

    python3 feedback.py -i out/my-reel/review_feedback.json
    python3 feedback.py -i out/my-reel/review_feedback.json --extract-frames out/my-reel/qa-crops/
"""

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(os.environ.get("CREATIVE_STACK_ROOT",
                                Path(__file__).resolve().parents[3]))
sys.path.insert(0, str(REPO_ROOT / "scripts"))
import hostenv  # noqa: E402


def load_feedback(path):
    """Load and normalize a `review_feedback.json` payload."""
    p = Path(path)
    data = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError(f"{path}: expected JSON object")
    anns = data.get("annotations") or []
    edits = data.get("script_edits") or []
    return {
        "version": int(data.get("version", 1)),
        "project": str(data.get("project", p.parent.name)),
        "annotations": anns,
        "script_edits": edits,
    }


def summarize_feedback(doc):
    """Group annotations by kind and produce a deterministic markdown checklist."""
    lines = [f"# Editorial Review Feedback — {doc['project']}", ""]
    if not doc["annotations"] and not doc["script_edits"]:
        lines.append("No annotations recorded — approved as-is.")
        return "\n".join(lines) + "\n"

    by_kind = {}
    for ann in doc["annotations"]:
        by_kind.setdefault(ann.get("kind", "other"), []).append(ann)

    for kind in ("video", "image", "audio", "text", "other"):
        items = by_kind.get(kind) or []
        if not items:
            continue
        lines.append(f"## {kind.capitalize()} ({len(items)})")
        for item in items:
            loc_parts = []
            if item.get("start") is not None:
                loc_parts.append(f"{item['start']:.2f}s–{item.get('end', item['start']):.2f}s")
            elif item.get("at") is not None:
                loc_parts.append(f"@{item['at']:.2f}s")
            if item.get("box_2d"):
                loc_parts.append(f"box={item['box_2d']}")
            elif item.get("point"):
                loc_parts.append(f"pin={item['point']}")
            loc = f" ({', '.join(loc_parts)})" if loc_parts else ""
            lines.append(
                f"- [{item.get('tag', 'note')}] `{item.get('asset', '?')}`{loc}: "
                f"{item.get('comment', '').strip()}"
            )
        lines.append("")

    if doc["script_edits"]:
        lines.append(f"## Inline Script / Caption Edits ({len(doc['script_edits'])})")
        for ed in doc["script_edits"]:
            lines.append(f"- `{ed.get('path', '?')}` updated ({len(ed.get('updated_content', ''))} chars)")
        lines.append("")
    return "\n".join(lines)


# Inline edits from the Review Studio only ever target its text assets.
EDITABLE_EXTS = {".srt", ".vtt", ".md", ".txt"}


def _inside(root, rel):
    """Resolve `rel` under `root`; None if it escapes (traversal or symlink)."""
    target = (root / str(rel).lstrip("/")).resolve()
    try:
        target.relative_to(root)
    except ValueError:
        return None
    return target


def _safe_name(raw, fallback):
    """A frame file name that cannot leave the output directory."""
    name = re.sub(r"[^A-Za-z0-9_.-]+", "-", str(raw)).strip(".-")
    return name or fallback


def _rasterize_svg(src, dst):
    """Rasterize an SVG asset to PNG so Pillow can draw annotation markup on it."""
    rsvg = hostenv.which("rsvg-convert")
    if rsvg:
        subprocess.run([rsvg, "-w", "1600", "-o", str(dst), str(src)], check=True)
        return True
    magick = hostenv.magick_cmd()
    if magick:
        subprocess.run([*magick, str(src), str(dst)], check=True)
        return True
    return False


def extract_annotated_frames(doc, project_dir, out_dir):
    """Extract paused video frames and overlay the user's box/pin onto PNGs for agent vision."""
    has_video = any(item.get("kind") == "video" for item in doc["annotations"])
    ffmpeg = hostenv.ffmpeg_bin("ffmpeg") if has_video else None
    if has_video and not ffmpeg:
        sys.exit("❌ ffmpeg required to extract annotated video frames. " + hostenv.ffmpeg_install_hint())
    from PIL import Image, ImageDraw  # noqa: PLC0415

    project_dir = Path(project_dir).resolve()
    out_dir = Path(out_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    written = []
    for idx, item in enumerate(doc["annotations"], 1):
        kind = item.get("kind")
        if kind not in ("video", "image"):
            continue
        src = _inside(project_dir, item.get("asset", ""))
        if src is None:
            print(f"! skipped note {idx}: asset is outside the project", file=sys.stderr)
            continue
        if not src.is_file():
            continue
        # The index keeps names unique even when imported ids repeat.
        dst = out_dir / f"{idx:03d}-{_safe_name(item.get('id', ''), 'note')}.png"
        if dst.is_symlink():
            print(f"! skipped note {idx}: output path is a symlink", file=sys.stderr)
            continue
        if kind == "video":
            at = float(item.get("at") or 0.0)
            subprocess.run([
                ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                "-ss", f"{at:.3f}", "-i", str(src), "-frames:v", "1", str(dst),
            ], check=True)
            img = Image.open(dst).convert("RGB")
        elif src.suffix.lower() == ".svg":
            if not _rasterize_svg(src, dst):
                print(f"! skipped note {idx}: rsvg-convert (or ImageMagick) required to rasterize {src.name}",
                      file=sys.stderr)
                continue
            img = Image.open(dst).convert("RGB")
        else:
            img = Image.open(src).convert("RGB")
        draw = ImageDraw.Draw(img)
        w, h = img.size
        if item.get("box_2d"):
            ymin, xmin, ymax, xmax = item["box_2d"]
            draw.rectangle(
                [(xmin / 1000.0) * w, (ymin / 1000.0) * h,
                 (xmax / 1000.0) * w, (ymax / 1000.0) * h],
                outline=(255, 64, 64), width=max(3, w // 240),
            )
        elif item.get("point"):
            py, px = item["point"]
            cx, cy = (px / 1000.0) * w, (py / 1000.0) * h
            r = max(8, w // 120)
            draw.ellipse([cx - r, cy - r, cx + r, cy + r], outline=(255, 64, 64), width=3)
        img.save(dst)
        written.append(dst)
    return written


def apply_script_edits(doc, root):
    """Apply validated inline script edits inside `root`, skipping malformed entries."""
    root = Path(root).resolve()
    applied = []
    for idx, ed in enumerate(doc.get("script_edits") or [], 1):
        if not isinstance(ed, dict) or not isinstance(ed.get("path"), str):
            print(f"! skipped edit {idx}: malformed edit record", file=sys.stderr)
            continue
        if "updated_content" not in ed or not isinstance(ed.get("updated_content"), str):
            print(f"! skipped edit {idx} ({ed.get('path')!r}): missing string 'updated_content'",
                  file=sys.stderr)
            continue
        target = _inside(root, ed["path"])
        if (target is None or target.suffix.lower() not in EDITABLE_EXTS
                or not target.is_file()
                or any(part.startswith(".") for part in target.relative_to(root).parts)):
            print(f"! skipped edit to {ed.get('path')!r}: not an existing reviewable text file in the project",
                  file=sys.stderr)
            continue
        target.write_text(ed["updated_content"], encoding="utf-8")
        applied.append(target)
        print(f"✓ applied inline text edit → {target.relative_to(root)}")
    return applied


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("-i", "--input", required=True, help="path to review_feedback.json")
    ap.add_argument("--extract-frames", help="directory to dump annotated frame PNGs")
    ap.add_argument("--apply-script-edits", action="store_true",
                    help="write queued inline script_edits back to their target files")
    args = ap.parse_args()

    fb_path = Path(args.input).resolve()
    doc = load_feedback(fb_path)
    print(summarize_feedback(doc))

    if args.apply_script_edits and doc["script_edits"]:
        apply_script_edits(doc, fb_path.parent)

    if args.extract_frames:
        frames = extract_annotated_frames(doc, fb_path.parent, args.extract_frames)
        print(f"✓ extracted {len(frames)} annotated frame(s) → {args.extract_frames}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
