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

"""Bridge between Creative Stack (brand tokens, storyboard, assets) and HyperFrames.

HyperFrames (`hyperframes`, Apache-2.0) renders plain HTML/CSS/JS/GSAP/
Three.js compositions into deterministic MP4/WebM via headless Chrome + FFmpeg,
completely locally with no account required.

This script:
  1. Emits `brand.css` from `brand/tokens.json` so every HyperFrames composition
     inherits the active brand palette, typography, gradients, and safe margins.
  2. Scaffolds a ready-to-render HyperFrames project (`init`) from a Production
     Charter (`charter.json`), an optional reviewed `storyboard.json`, and local
     images, video shorts, audio tracks, and Nano Banana 3 parallax layers —
     supporting `9:16` reels, `16:9` long-form videos, and `1:1` social cuts.
  3. Runs `hyperframes check`, `hyperframes render` (with telemetry disabled and
     optional `--start`/`--end` partial re-renders), and generates a labeled
     multi-frame contact sheet PNG for visual QA critique.

    python3 hf_bridge.py init -o out/my-reel --format 9:16 --title "Ship in 90s" \\
      --media clip1.mp4 --media hero.png --audio out/my-reel/master-audio.wav
    python3 hf_bridge.py brand-css -o out/my-reel/brand.css --mode dark
    python3 hf_bridge.py render -p out/my-reel -o out/my-reel/draft.mp4 --contact-sheet out/my-reel/qa.png
"""

import argparse
import html
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(os.environ.get("CREATIVE_STACK_ROOT",
                                Path(__file__).resolve().parents[3]))
sys.path.insert(0, str(REPO_ROOT / "scripts"))
import brand  # noqa: E402
import hostenv  # noqa: E402

FORMATS = {
    "16:9": (1920, 1080),
    "9:16": (1080, 1920),
    "1:1": (1080, 1080),
    "4:5": (1080, 1350),
}

IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".svg", ".gif"}
VIDEO_EXTS = {".mp4", ".mov", ".webm", ".mkv", ".m4v"}


def die(msg):
    print(f"❌ {msg}", file=sys.stderr)
    sys.exit(1)


def hf_env():
    """Environment for local HyperFrames runs with anonymous telemetry disabled."""
    env = dict(os.environ)
    env.setdefault("DO_NOT_TRACK", "1")
    env.setdefault("HYPERFRAMES_TELEMETRY", "0")
    return env


def brand_css_text(profile=None, mode="dark"):
    """Compile `brand/tokens.json` into a clean CSS custom-properties stylesheet."""
    tokens = brand.load(profile)
    palette = tokens["color"][mode]
    marks = [v for k, v in tokens["color"].get("brand", {}).items()
             if not k.startswith("$")]
    marks = (marks or [palette["accent"]] * 4)
    marks = (marks * 4)[:4]
    fonts = tokens.get("font", {})
    radius = tokens.get("radius", {})
    video = tokens.get("video", {})

    lines = [
        "/* Generated from brand/tokens.json by creative-stack hf_bridge.py */",
        ":root {",
        f"  --cs-bg: {palette['bg']};",
        f"  --cs-surface: {palette['surface']};",
        f"  --cs-text: {palette['text']};",
        f"  --cs-muted: {palette['textMuted']};",
        f"  --cs-accent: {palette['accent']};",
        f"  --cs-brand-1: {marks[0]};",
        f"  --cs-brand-2: {marks[1]};",
        f"  --cs-brand-3: {marks[2]};",
        f"  --cs-brand-4: {marks[3]};",
        f"  --cs-font-display: {fonts.get('display', 'Inter, system-ui, sans-serif')};",
        f"  --cs-font-body: {fonts.get('body', 'Inter, system-ui, sans-serif')};",
        f"  --cs-font-mono: {fonts.get('mono', 'JetBrains Mono, monospace')};",
        f"  --cs-radius: {radius.get('lg', 16)}px;",
        f"  --cs-safe-margin: {video.get('safeMargin', 64)}px;",
    ]
    for name, value in tokens.get("gradient", {}).items():
        if not name.startswith("$"):
            lines.append(f"  --cs-gradient-{name}: {value};")
    lines.append("}")
    return "\n".join(lines) + "\n"


def media_kind(path):
    ext = Path(path).suffix.lower()
    if ext in VIDEO_EXTS:
        return "video"
    if ext in IMAGE_EXTS:
        return "image"
    return "asset"


def probe_duration(path):
    """Return media duration in seconds via ffprobe, or None if unavailable."""
    ffprobe = hostenv.ffmpeg_bin("ffprobe") or shutil.which("ffprobe")
    if not ffprobe:
        return None
    try:
        out = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries", "format=duration",
             "-of", "default=nw=1:nk=1", str(path)],
            capture_output=True, text=True, check=False,
        )
        val = float((out.stdout or "").strip())
        return val if val > 0 else None
    except (OSError, ValueError):
        return None


def stage_asset(src_path, assets_dir, prefix):
    """Copy `src_path` into `assets_dir` without clobbering or raising SameFileError.

    Files already inside `assets_dir` are reused in place; external files get
    a deterministic prefix (`01-`, `voice-`, etc.) so same-named inputs from
    different directories remain distinct.
    """
    resolved_assets = Path(assets_dir).resolve()
    resolved_src = Path(src_path).expanduser().resolve()
    if not resolved_src.is_file():
        die(f"asset file not found: {resolved_src}")
    try:
        rel_existing = resolved_src.relative_to(resolved_assets)
        return f"assets/{rel_existing.as_posix()}"
    except ValueError:
        pass
    dest = (resolved_assets / f"{prefix}-{resolved_src.name}").resolve()
    if dest != resolved_src:
        shutil.copy2(resolved_src, dest)
    return f"assets/{dest.name}"


def fit_scenes_to_duration(scenes, target_duration):
    """Scale scene durations proportionally if `target_duration` exceeds them."""
    if not scenes or not target_duration:
        return scenes
    total = sum(float(s.get("duration", 4.0)) for s in scenes)
    if total <= 0 or target_duration <= total + 0.1:
        return scenes
    scale = target_duration / total
    out = []
    for s in scenes:
        copy = dict(s)
        copy["duration"] = round(float(s.get("duration", 4.0)) * scale, 3)
        out.append(copy)
    return out


def build_composition_html(title, subtitle, width, height, fps, scenes,
                           audio_tracks=None):
    """Build a deterministic, seekable HyperFrames `index.html` composition."""
    total_dur = round(sum(float(s.get("duration", 4.0)) for s in scenes), 3)
    scene_blocks = []
    cursor = 0.0
    for idx, scene in enumerate(scenes, 1):
        dur = float(scene.get("duration", 4.0))
        sid = scene.get("id") or f"scene-{idx:02d}"
        kind = scene.get("kind", "title")
        heading = html.escape(str(scene.get("heading") or title))
        body = html.escape(str(scene.get("body") or subtitle or ""))
        src = scene.get("src")

        inner = []
        if kind == "video" and src:
            inner.append(
                f'      <video class="cs-media" src="{html.escape(src)}" '
                f'data-start="{cursor:.3f}" data-duration="{dur:.3f}" '
                f'muted playsinline></video>'
            )
            if scene.get("heading"):
                inner.append(f'      <div class="cs-overlay"><h2>{heading}</h2></div>')
        elif kind == "image" and src:
            inner.append(
                f'      <img class="cs-media cs-kenburns" src="{html.escape(src)}" alt="{heading}" />'
            )
            if scene.get("heading"):
                inner.append(f'      <div class="cs-overlay"><h2>{heading}</h2><p>{body}</p></div>')
        elif kind == "parallax" and scene.get("layers"):
            for li, layer_src in enumerate(scene["layers"]):
                depth = round((li + 1) / max(1, len(scene["layers"])), 3)
                inner.append(
                    f'      <img class="cs-layer" data-depth="{depth}" '
                    f'src="{html.escape(layer_src)}" alt="layer-{li + 1}" />'
                )
            if scene.get("heading"):
                inner.append(f'      <div class="cs-overlay"><h2>{heading}</h2></div>')
        else:
            inner.append('      <div class="cs-card">')
            inner.append(f'        <span class="cs-kicker">{html.escape(scene.get("kicker", ""))}</span>')
            inner.append(f'        <h1>{heading}</h1>')
            if body:
                inner.append(f'        <p>{body}</p>')
            inner.append('      </div>')

        scene_blocks.append(
            f'    <section id="{html.escape(sid)}" class="cs-scene cs-kind-{html.escape(kind)}" '
            f'data-start="{cursor:.3f}" data-duration="{dur:.3f}">\n'
            + "\n".join(inner) + "\n    </section>"
        )
        cursor += dur

    audio_tags = []
    for tr in audio_tracks or []:
        src = html.escape(str(tr["src"]))
        start = float(tr.get("start", 0.0))
        vol = float(tr.get("volume", 1.0))
        audio_tags.append(
            f'    <audio src="{src}" data-start="{start:.3f}" data-volume="{vol:.2f}"></audio>'
        )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <title>{html.escape(title)}</title>
  <link rel="stylesheet" href="brand.css" />
  <style>
    * {{ box-sizing: border-box; margin: 0; padding: 0; }}
    html, body {{
      width: {width}px; height: {height}px; overflow: hidden;
      background: var(--cs-bg); color: var(--cs-text);
      font-family: var(--cs-font-body);
    }}
    #root {{ position: relative; width: 100%; height: 100%; }}
    .cs-scene {{
      position: absolute; inset: 0; opacity: 0;
      display: flex; align-items: center; justify-content: center;
      padding: var(--cs-safe-margin);
      background: var(--cs-bg);
    }}
    .cs-scene:first-of-type {{ opacity: 1; }}
    .cs-card {{
      max-width: 82%; text-align: left;
      background: linear-gradient(135deg, rgba(255,255,255,0.06), rgba(255,255,255,0.02));
      border: 1px solid rgba(255,255,255,0.12);
      border-radius: var(--cs-radius);
      padding: 48px 56px;
      box-shadow: 0 24px 64px rgba(0,0,0,0.45);
    }}
    .cs-kicker {{
      display: inline-block; font-family: var(--cs-font-mono);
      font-size: 20px; letter-spacing: 0.14em; text-transform: uppercase;
      color: var(--cs-accent); margin-bottom: 18px;
    }}
    h1 {{
      font-family: var(--cs-font-display); font-size: {64 if width < height else 76}px;
      line-height: 1.08; font-weight: 700; margin-bottom: 18px;
    }}
    h2 {{
      font-family: var(--cs-font-display); font-size: {44 if width < height else 52}px;
      line-height: 1.12; font-weight: 700;
    }}
    p {{ font-size: 28px; line-height: 1.45; color: var(--cs-muted); }}
    .cs-media, .cs-layer {{
      position: absolute; inset: 0; width: 100%; height: 100%;
      object-fit: cover; will-change: transform;
    }}
    .cs-overlay {{
      position: absolute; left: var(--cs-safe-margin); right: var(--cs-safe-margin);
      bottom: calc(var(--cs-safe-margin) * 1.4);
      padding: 24px 32px; border-radius: var(--cs-radius);
      background: rgba(12, 14, 18, 0.72); backdrop-filter: blur(16px);
      border: 1px solid rgba(255,255,255,0.12);
    }}
  </style>
</head>
<body>
  <div id="root" data-composition-id="main" data-width="{width}" data-height="{height}"
       data-fps="{fps}" data-duration="{total_dur:.3f}">
{chr(10).join(scene_blocks)}
{chr(10).join(audio_tags)}
  </div>
  <script>
    // Deterministic HyperFrames timeline registry + seek(t) driver.
    (function () {{
      const rootEl = document.getElementById("root");
      const totalDuration = parseFloat(rootEl.dataset.duration || "{total_dur:.3f}");
      const scenes = Array.from(document.querySelectorAll(".cs-scene")).map((el, index) => ({{
        el,
        index,
        start: parseFloat(el.dataset.start || "0"),
        duration: parseFloat(el.dataset.duration || "4"),
      }}));
      window.__csScenes = scenes;

      let currentTime = 0;
      let isPaused = true;

      function applyFrame(t) {{
        currentTime = Math.max(0, Math.min(totalDuration, Number(t) || 0));
        const pending = [];
        const lastIndex = scenes.length - 1;
        for (const s of scenes) {{
          const local = currentTime - s.start;
          const isLast = s.index === lastIndex;
          const active = local >= 0 && (local < s.duration || (isLast && local <= s.duration));
          const fade = Math.min(0.35, s.duration * 0.25);
          let alpha = 0;
          if (active) {{
            const fadeIn = s.index === 0 ? 1 : Math.min(1, local / Math.max(0.001, fade));
            const fadeOut = isLast ? 1 : Math.min(1, (s.duration - local) / Math.max(0.001, fade));
            alpha = Math.max(0, Math.min(1, fadeIn, fadeOut));
          }}
          s.el.style.opacity = alpha.toFixed(4);
          const p = Math.max(0, Math.min(1, local / Math.max(0.001, s.duration)));
          const kb = s.el.querySelector(".cs-kenburns");
          if (kb) {{
            const scale = 1.0 + 0.08 * p;
            const tx = (p - 0.5) * -2.5;
            kb.style.transform = `scale(${{scale.toFixed(4)}}) translateX(${{tx.toFixed(2)}}%)`;
          }}
          for (const layer of s.el.querySelectorAll(".cs-layer")) {{
            const depth = parseFloat(layer.dataset.depth || "0.5");
            const scale = 1.02 + depth * 0.08 * p;
            const ty = (p - 0.5) * depth * -18;
            layer.style.transform = `scale(${{scale.toFixed(4)}}) translateY(${{ty.toFixed(2)}}px)`;
          }}
          const vid = s.el.querySelector("video");
          if (vid && active && Number.isFinite(vid.duration) && vid.duration > 0) {{
            const want = Math.min(vid.duration - 0.04, Math.max(0, local));
            if (Math.abs(vid.currentTime - want) > 1e-3) {{
              // Media seeking is asynchronous: wait for the decoded frame so a
              // frame-by-frame capture doesn't screenshot the previous one.
              pending.push(new Promise((resolve) => {{
                const done = () => {{ vid.removeEventListener("seeked", done); resolve(); }};
                vid.addEventListener("seeked", done);
                setTimeout(done, 2000);
              }}));
              vid.currentTime = want;
            }}
          }}
        }}
        return pending;
      }}

      // Paused timeline registered on window.__timelines["main"] per HyperFrames lint contract.
      const mainTimeline = {{
        duration: () => totalDuration,
        totalDuration: () => totalDuration,
        paused: (val) => {{
          if (typeof val === "boolean") {{ isPaused = val; return mainTimeline; }}
          return isPaused;
        }},
        pause: () => {{ isPaused = true; return mainTimeline; }},
        play: () => {{ isPaused = false; return mainTimeline; }},
        time: (t) => {{
          if (t === undefined) return currentTime;
          applyFrame(t);
          return mainTimeline;
        }},
        seek: (t) => {{
          applyFrame(t);
          return mainTimeline;
        }},
        progress: (p) => {{
          if (p === undefined) return totalDuration > 0 ? currentTime / totalDuration : 0;
          applyFrame(p * totalDuration);
          return mainTimeline;
        }},
      }};

      window.__timelines = window.__timelines || {{}};
      window.__timelines.main = mainTimeline;

      window.seek = async function (t) {{
        const pending = applyFrame(t);
        if (pending.length) await Promise.all(pending);
      }};
      window.__hfSeek = window.seek;
      mainTimeline.pause();
      mainTimeline.seek(0);
    }})();
  </script>
</body>
</html>
"""


def build_contact_sheet(video_path, sheet_path, cols=3, rows=2, tile_width=480):
    """Render a labeled 3x2 keyframe contact sheet PNG from a rendered MP4."""
    ffmpeg = hostenv.ffmpeg_bin("ffmpeg")
    ffprobe = hostenv.ffmpeg_bin("ffprobe")
    if not ffmpeg or not ffprobe:
        die("ffmpeg/ffprobe required to build contact sheet. "
            + hostenv.ffmpeg_install_hint())
    probe = subprocess.run(
        [ffprobe, "-v", "error", "-show_entries", "format=duration",
         "-of", "default=nw=1:nk=1", str(video_path)],
        capture_output=True, text=True, check=True,
    )
    dur = max(0.5, float(probe.stdout.strip() or "1.0"))
    total = cols * rows
    fps_val = total / dur
    vf = (
        f"fps={fps_val:.6f},scale={tile_width}:-2,"
        f"drawtext=text='%{{pts\\:hms}}':x=10:y=10:fontsize=20:fontcolor=white:"
        f"box=1:boxcolor=black@0.65:boxborderw=4,"
        f"tile={cols}x{rows}:padding=6:margin=6:color=0x111318"
    )
    Path(sheet_path).parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
         "-i", str(video_path), "-vf", vf, "-frames:v", "1", str(sheet_path)],
        check=True,
    )
    return Path(sheet_path)


def cmd_brand_css(args):
    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(brand_css_text(args.brand, args.mode), encoding="utf-8")
    print(f"✓ {out}")
    return 0


def _load_existing_storyboard(sb_path, project_dir, assets_dir):
    """Load a reviewed storyboard.json and ensure any referenced media is staged."""
    data = json.loads(sb_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("scenes"), list) or not data["scenes"]:
        return None
    scenes = []
    for idx, scene in enumerate(data["scenes"], 1):
        if not isinstance(scene, dict):
            continue
        item = dict(scene)
        src = item.get("src")
        if src:
            cand = (project_dir / src) if not Path(src).is_absolute() else Path(src)
            if cand.is_file():
                item["src"] = stage_asset(cand, assets_dir, f"{idx:02d}")
        if isinstance(item.get("layers"), list):
            staged_layers = []
            for li, layer in enumerate(item["layers"], 1):
                cand = (project_dir / layer) if not Path(layer).is_absolute() else Path(layer)
                if cand.is_file():
                    staged_layers.append(stage_asset(cand, assets_dir, f"{idx:02d}-l{li:02d}"))
                else:
                    staged_layers.append(layer)
            item["layers"] = staged_layers
        scenes.append(item)
    audio = []
    for tr in data.get("audio") or []:
        if not isinstance(tr, dict) or not tr.get("src"):
            continue
        item = dict(tr)
        cand = (project_dir / item["src"]) if not Path(item["src"]).is_absolute() else Path(item["src"])
        if cand.is_file():
            item["src"] = stage_asset(cand, assets_dir, item.get("role", "audio"))
        audio.append(item)
    return data, scenes, audio


def cmd_init(args):
    project_dir = Path(args.output)
    assets_dir = project_dir / "assets"
    assets_dir.mkdir(parents=True, exist_ok=True)

    width, height = FORMATS[args.format]
    (project_dir / "brand.css").write_text(
        brand_css_text(args.brand, args.mode), encoding="utf-8")

    sb_path = Path(args.storyboard) if args.storyboard else (project_dir / "storyboard.json")
    preserved_sb = None
    if sb_path.is_file() and not args.overwrite_storyboard:
        preserved_sb = _load_existing_storyboard(sb_path, project_dir, assets_dir)

    audio_tracks = []
    audio_durations = []
    for role, path_arg, vol in (("voice", args.audio, 1.0), ("music", args.music, 0.25)):
        if path_arg:
            staged = stage_asset(path_arg, assets_dir, role)
            audio_tracks.append({"role": role, "src": staged,
                                 "start": 0.0, "volume": vol})
            dur = probe_duration(project_dir / staged)
            if dur:
                audio_durations.append(dur)

    if preserved_sb is not None:
        sb_data, scenes, existing_audio = preserved_sb
        if not audio_tracks and existing_audio:
            audio_tracks = existing_audio
        width = int(sb_data.get("width", width))
        height = int(sb_data.get("height", height))
        fps = int(sb_data.get("fps", args.fps))
        title = sb_data.get("title") or args.title
        subtitle = sb_data.get("subtitle", args.subtitle)
    else:
        fps = args.fps
        title = args.title
        subtitle = args.subtitle
        scenes = [{
            "id": "hook",
            "kind": "title",
            "kicker": args.kicker or "CREATIVE STACK",
            "heading": title,
            "body": subtitle or "",
            "duration": args.hook_duration,
        }]

        for idx, media in enumerate(args.media or [], 1):
            staged = stage_asset(media, assets_dir, f"{idx:02d}")
            kind = media_kind(staged)
            scenes.append({
                "id": f"shot-{idx:02d}",
                "kind": kind,
                "src": staged,
                "heading": "",
                "duration": args.shot_duration,
            })

        if args.cta:
            scenes.append({
                "id": "outro",
                "kind": "title",
                "kicker": "NEXT STEP",
                "heading": args.cta,
                "body": args.url or "",
                "duration": 3.5,
            })

        target_dur = args.duration or (max(audio_durations) if audio_durations else None)
        scenes = fit_scenes_to_duration(scenes, target_dur)

    html_text = build_composition_html(
        title, subtitle, width, height, fps, scenes, audio_tracks)
    (project_dir / "index.html").write_text(html_text, encoding="utf-8")

    if preserved_sb is None or args.storyboard:
        plan = {
            "version": 1,
            "engine": "hyperframes",
            "title": title,
            "format": args.format,
            "width": width,
            "height": height,
            "fps": fps,
            "mode": args.mode,
            "brand": args.brand or "default",
            "scenes": scenes,
            "audio": audio_tracks,
        }
        (project_dir / "storyboard.json").write_text(
            json.dumps(plan, indent=2) + "\n", encoding="utf-8")

    (project_dir / "hyperframes.json").write_text(
        json.dumps({
            "entry": "index.html",
            "width": width,
            "height": height,
            "fps": fps,
            "telemetry": False,
        }, indent=2) + "\n",
        encoding="utf-8",
    )

    total_dur = round(sum(float(s.get("duration", 4.0)) for s in scenes), 2)
    print(f"✓ Scaffolded HyperFrames project → {project_dir}")
    print(f"  format: {args.format} ({width}x{height} @{fps}fps), {len(scenes)} scene(s), {total_dur}s")
    if preserved_sb is not None:
        print(f"  storyboard: preserved from {sb_path}")
    print(f"  Next: hyperframes check {project_dir} && python3 hf_bridge.py render -p {project_dir} -o {project_dir}/draft.mp4")
    return 0


def cmd_render(args):
    project_dir = Path(args.project).resolve()
    out = Path(args.output).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    hf = hostenv.which("hyperframes")
    if not hf:
        die("hyperframes CLI not found. Install via the Creative Stack installer:\n"
            f"  python3 {REPO_ROOT}/scripts/packages.py --install --group video\n"
            "  (or: npm install --global hyperframes, requires Node >= 22.19)")

    if not args.skip_check:
        check = subprocess.run([hf, "check", str(project_dir)], env=hf_env(),
                               capture_output=True, text=True)
        if check.returncode != 0:
            print(check.stdout)
            print(check.stderr, file=sys.stderr)
            die("hyperframes check reported issues — fix them or pass --skip-check")

    cmd = [hf, "render", str(project_dir), "-o", str(out)]
    if args.start is not None:
        cmd += ["--start", str(args.start)]
    if args.end is not None:
        cmd += ["--end", str(args.end)]
    if args.no_motion_blur:
        cmd += ["--page-motion-blur", "off"]
    subprocess.run(cmd, env=hf_env(), check=True)
    print(f"✓ rendered {out}")

    if args.contact_sheet:
        sheet = build_contact_sheet(out, args.contact_sheet)
        print(f"✓ QA contact sheet → {sheet}")
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_css = sub.add_parser("brand-css", help="emit brand.css from brand/tokens.json")
    p_css.add_argument("-o", "--output", required=True)
    p_css.add_argument("--brand", default=None)
    p_css.add_argument("--mode", default="dark", choices=["dark", "light"])
    p_css.set_defaults(func=cmd_brand_css)

    p_init = sub.add_parser("init", help="scaffold a HyperFrames project")
    p_init.add_argument("-o", "--output", required=True, help="project directory")
    p_init.add_argument("--title", required=True)
    p_init.add_argument("--subtitle", default="")
    p_init.add_argument("--kicker", default="")
    p_init.add_argument("--cta", default="")
    p_init.add_argument("--url", default="")
    p_init.add_argument("--format", default="9:16", choices=sorted(FORMATS))
    p_init.add_argument("--fps", type=int, default=30)
    p_init.add_argument("--duration", type=float, default=None,
                        help="minimum total duration in seconds (default: covers attached audio)")
    p_init.add_argument("--hook-duration", type=float, default=3.5)
    p_init.add_argument("--shot-duration", type=float, default=4.0)
    p_init.add_argument("--storyboard", default=None,
                        help="existing storyboard.json to preserve and compile")
    p_init.add_argument("--overwrite-storyboard", action="store_true",
                        help="replace an existing storyboard.json with freshly scaffolded defaults")
    p_init.add_argument("--media", action="append", default=[],
                        help="image or video clip to add as a scene (repeatable)")
    p_init.add_argument("--audio", help="mastered audio track (or voiceover WAV)")
    p_init.add_argument("--music", help="optional separate music bed file")
    p_init.add_argument("--brand", default=None)
    p_init.add_argument("--mode", default="dark", choices=["dark", "light"])
    p_init.set_defaults(func=cmd_init)

    p_ren = sub.add_parser("render", help="check, render, and optionally generate QA contact sheet")
    p_ren.add_argument("-p", "--project", required=True)
    p_ren.add_argument("-o", "--output", required=True)
    p_ren.add_argument("--start", type=float, help="partial re-render start time (s)")
    p_ren.add_argument("--end", type=float, help="partial re-render end time (s)")
    p_ren.add_argument("--no-motion-blur", action="store_true",
                       help="pass --page-motion-blur off to HyperFrames render")
    p_ren.add_argument("--skip-check", action="store_true")
    p_ren.add_argument("--contact-sheet", help="write a 3x2 labeled keyframe PNG for QA")
    p_ren.set_defaults(func=cmd_render)

    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
