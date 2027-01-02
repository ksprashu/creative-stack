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

"""Run modular, 100%-code procedural Blender Cycles scenes headlessly (no MCP).

Replaces stateful interactive Blender MCP editing with reproducible multi-file
Python (`bpy`) scene packages and a fast keyframe contact-sheet critique loop:

    # 1. Scaffold a modular procedural 3D scene package
    python3 scene.py scaffold -o out/hero-3d --width 1080 --height 1920 --frames 90

    # 2. Fast denoised preview of 4 keyframes -> labeled contact sheet for visual critique
    python3 scene.py preview -s out/hero-3d --frames 1,30,60,90 --samples 16 --scale 0.25 \\
      --contact-sheet out/hero-3d/preview.png

    # 3. Final Cycles GPU render -> H.264 MP4 (or ProRes 4444 alpha .mov)
    python3 scene.py render -s out/hero-3d -o out/hero-3d/hero.mp4 --samples 128 --gpu
"""

import argparse
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import blendlib as B  # noqa: E402

sys.path.insert(0, str(B.REPO_ROOT / "scripts"))
import brand  # noqa: E402
import hostenv  # noqa: E402

RUNNER = Path(__file__).resolve().parent / "_scene_runner.py"


def parse_frame_list(raw):
    """Parse `'1,30,60,90'` into sorted unique positive frame ints."""
    out = []
    for tok in str(raw or "").split(","):
        tok = tok.strip()
        if not tok:
            continue
        val = int(tok)
        if val < 1:
            raise ValueError(f"frame index must be >= 1, got {val}")
        out.append(val)
    if not out:
        raise ValueError("empty frame list")
    return sorted(set(out))


SCENE_FILES = ("params.json", "world.py", "assets.py", "camera.py", "compositor.py", "main.py")


def scaffold_scene(scene_dir, width=1920, height=1080, fps=30, frames=90,
                   brand_profile=None, mode="dark"):
    """Write a clean modular procedural Blender scene package (`params.json` + 5 `.py` modules)."""
    tokens = brand.load(brand_profile)
    palette = B.palette(tokens, mode)
    scene_dir = Path(scene_dir)
    # Never scaffold over a scene someone has already edited.
    existing = [name for name in SCENE_FILES if (scene_dir / name).exists()]
    if existing:
        B.die(f"{scene_dir} already has {', '.join(existing)}; "
              "scaffold into a new directory instead")
    scene_dir.mkdir(parents=True, exist_ok=True)

    params = {
        "seed": 42,
        "width": width,
        "height": height,
        "fps": fps,
        "frames": frames,
        "palette": palette,
        "focal_length_mm": 50.0,
        "dof_fstop": 2.8,
        "sun_elevation_deg": 24.0,
        "mist_density": 0.012,
    }
    (scene_dir / "params.json").write_text(json.dumps(params, indent=2) + "\n", encoding="utf-8")

    (scene_dir / "world.py").write_text('''"""Procedural sky, lighting, and volumetric atmosphere."""
import math
import bpy


def build_world(scene, params):
    world = bpy.data.worlds.new("ProceduralWorld")
    scene.world = world
    world.use_nodes = True
    nt = world.node_tree
    nt.nodes.clear()

    out = nt.nodes.new("ShaderNodeOutputWorld")
    bg = nt.nodes.new("ShaderNodeBackground")
    sky = nt.nodes.new("ShaderNodeTexSky")
    sky.sky_type = "NISHITA"
    sky.sun_elevation = math.radians(float(params.get("sun_elevation_deg", 24.0)))
    sky.sun_rotation = math.radians(38.0)
    bg.inputs["Strength"].default_value = 0.7
    nt.links.new(sky.outputs["Color"], bg.inputs["Color"])
    nt.links.new(bg.outputs["Background"], out.inputs["Surface"])

    # Subtle key + rim studio lights for crisp silhouette separation
    key_data = bpy.data.lights.new("KeyLight", type="AREA")
    key_data.energy = 600.0
    key_data.size = 4.0
    key = bpy.data.objects.new("KeyLight", key_data)
    key.location = (4.5, -5.0, 5.2)
    scene.collection.objects.link(key)
''', encoding="utf-8")

    (scene_dir / "assets.py").write_text('''"""Procedural geometry and physically based shader builders."""
import math
import bpy


def _srgb_to_linear(hex_col):
    v = hex_col.lstrip("#")
    vals = []
    for i in (0, 2, 4):
        c = int(v[i:i + 2], 16) / 255.0
        vals.append(c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4)
    return (*vals, 1.0)


def build_assets(scene, params):
    accent = (params.get("palette") or {}).get("accent", "#1A73E8")
    bpy.ops.mesh.primitive_ico_sphere_add(subdivisions=4, radius=1.1, location=(0, 0, 1.2))
    hero = bpy.context.active_object
    hero.name = "HeroSubject"
    bpy.ops.object.shade_smooth()

    mat = bpy.data.materials.new("HeroMaterial")
    mat.use_nodes = True
    bsdf = mat.node_tree.nodes.get("Principled BSDF")
    bsdf.inputs["Base Color"].default_value = _srgb_to_linear(accent)
    bsdf.inputs["Metallic"].default_value = 0.35
    bsdf.inputs["Roughness"].default_value = 0.22
    hero.data.materials.append(mat)

    # Animate gentle levitation + rotation across the scene frame range
    frames = int(params.get("frames", 90))
    for f in (1, frames // 2, frames):
        t = (f - 1) / max(1, frames - 1)
        hero.location.z = 1.2 + 0.18 * math.sin(t * 2.0 * math.pi)
        hero.rotation_euler.z = t * 2.0 * math.pi
        hero.keyframe_insert(data_path="location", frame=f)
        hero.keyframe_insert(data_path="rotation_euler", frame=f)

    bpy.ops.mesh.primitive_plane_add(size=18.0, location=(0, 0, 0))
    floor = bpy.context.active_object
    floor.name = "StageFloor"
    return {"hero": hero, "floor": floor}
''', encoding="utf-8")

    (scene_dir / "camera.py").write_text('''"""Procedural camera rig with smooth orbit and depth of field."""
import math
import bpy
import mathutils


def build_camera(scene, params, target=(0.0, 0.0, 1.1)):
    cam_data = bpy.data.cameras.new("MainCamera")
    cam_data.lens = float(params.get("focal_length_mm", 50.0))
    cam_data.dof.use_dof = True
    cam_data.dof.aperture_fstop = float(params.get("dof_fstop", 2.8))
    cam = bpy.data.objects.new("MainCamera", cam_data)
    scene.collection.objects.link(cam)
    scene.camera = cam

    frames = int(params.get("frames", 90))
    target_vec = mathutils.Vector(target)
    for f in range(1, frames + 1, max(1, frames // 12)):
        t = (f - 1) / max(1, frames - 1)
        angle = math.radians(-35.0 + 70.0 * t)
        dist = 5.4 - 0.6 * math.sin(t * math.pi)
        cam.location = (dist * math.sin(angle), -dist * math.cos(angle), 2.0 + 0.25 * t)
        direction = target_vec - cam.location
        cam.rotation_euler = direction.to_track_quat("-Z", "Y").to_euler()
        cam_data.dof.focus_distance = direction.length
        cam.keyframe_insert(data_path="location", frame=f)
        cam.keyframe_insert(data_path="rotation_euler", frame=f)
        cam_data.dof.keyframe_insert(data_path="focus_distance", frame=f)
    return cam
''', encoding="utf-8")

    (scene_dir / "compositor.py").write_text('''"""Compositor pass: subtle bloom/glare and clean color polish."""
def build_compositor(scene, params):
    # Blender 5 replaced scene.node_tree with node-group compositing; this
    # scaffold targets the 4.x API, so skip the pass there instead of failing.
    if not hasattr(scene, "node_tree"):
        print("CS: compositor pass skipped (Blender 5 compositing API not scaffolded yet)")
        return
    scene.use_nodes = True
    nt = scene.node_tree
    nt.nodes.clear()
    rl = nt.nodes.new("CompositorNodeRLayers")
    glare = nt.nodes.new("CompositorNodeGlare")
    glare.glare_type = "FOG_GLOW"
    glare.quality = "MEDIUM"
    glare.threshold = 1.2
    glare.size = 7
    comp = nt.nodes.new("CompositorNodeComposite")
    nt.links.new(rl.outputs["Image"], glare.inputs["Image"])
    nt.links.new(glare.outputs["Image"], comp.inputs["Image"])
''', encoding="utf-8")

    (scene_dir / "main.py").write_text('''"""Scene entrypoint invoked by Creative Stack `_scene_runner.py`."""
import bpy
from assets import build_assets
from camera import build_camera
from compositor import build_compositor
from world import build_world


def build(params: dict):
    scene = bpy.context.scene
    build_world(scene, params)
    build_assets(scene, params)
    build_camera(scene, params)
    build_compositor(scene, params)
''', encoding="utf-8")
    return scene_dir


def stitch_contact_sheet(frame_paths, sheet_path, cols=2):
    """Combine rendered keyframe PNGs into a labeled contact sheet PNG."""
    from PIL import Image, ImageDraw  # noqa: PLC0415

    imgs = [Image.open(p).convert("RGB") for p in frame_paths]
    if not imgs:
        B.die("no rendered preview frames found")
    w, h = imgs[0].size
    cols = max(1, min(cols, len(imgs)))
    rows = math.ceil(len(imgs) / cols)
    pad = 12
    canvas = Image.new("RGB", (cols * w + (cols + 1) * pad, rows * h + (rows + 1) * pad), (16, 18, 24))
    draw = ImageDraw.Draw(canvas)
    for idx, (path, img) in enumerate(zip(frame_paths, imgs)):
        r, c = divmod(idx, cols)
        x = pad + c * (w + pad)
        y = pad + r * (h + pad)
        canvas.paste(img, (x, y))
        label = path.stem
        draw.rectangle([x + 6, y + 6, x + 12 + len(label) * 7, y + 26], fill=(0, 0, 0))
        draw.text((x + 10, y + 10), label, fill=(255, 255, 255))
    out = Path(sheet_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out)
    return out


def run_blender_scene(job, verbose=False):
    blender = B.blender_bin()
    env = dict(os.environ)
    env["CREATIVE_STACK_SCENE_JOB"] = json.dumps(job)
    # Without --python-exit-code a Python error inside Blender still exits 0.
    cmd = [str(blender), "-b", "--factory-startup", "--python-exit-code", "1",
           "--python", str(RUNNER)]
    proc = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE,
                            stderr=subprocess.STDOUT, text=True)
    tail = []
    for line in proc.stdout:
        text = line.rstrip()
        if verbose:
            print(text)
        elif text.startswith("CS: "):
            print(f"  {B.DIM}{text[4:]}{B.RESET}")
        tail.append(text)
        tail = tail[-40:]
    rc = proc.wait()
    if rc != 0:
        B.die(f"Blender scene render failed (exit {rc}):\n" + "\n".join(tail[-15:]))


def load_params(scene_dir, overrides=None):
    pfile = Path(scene_dir) / "params.json"
    params = json.loads(pfile.read_text(encoding="utf-8")) if pfile.is_file() else {}
    for pair in overrides or []:
        k, sep, v = pair.partition("=")
        if not sep:
            B.die(f"--set expects KEY=VALUE, got {pair!r}")
        try:
            params[k.strip()] = json.loads(v)
        except json.JSONDecodeError:
            params[k.strip()] = v
    return params


def cmd_scaffold(args):
    out = scaffold_scene(args.output, width=args.width, height=args.height,
                         fps=args.fps, frames=args.frames,
                         brand_profile=args.brand, mode=args.mode)
    print(f"✓ Scaffolded procedural Blender scene → {out}")
    print(f"  Edit assets.py / world.py / camera.py / params.json, then run:")
    print(f"  python3 scene.py preview -s {out} --frames 1,30,60,90 --contact-sheet {out}/preview.png")
    return 0


def cmd_preview(args):
    scene_dir = Path(args.scene).resolve()
    if not (scene_dir / "main.py").is_file():
        B.die(f"missing {scene_dir / 'main.py'}")
    frames = parse_frame_list(args.frames)
    params = load_params(scene_dir, args.set)
    if args.out_dir:
        out_dir = Path(args.out_dir).resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        cleanup = False
    elif args.contact_sheet:
        out_dir = Path(tempfile.mkdtemp(prefix="cs-scene-prev-"))
        cleanup = True
    else:
        out_dir = scene_dir / "preview"
        out_dir.mkdir(parents=True, exist_ok=True)
        cleanup = False
    try:
        job = {
            "scene_dir": str(scene_dir),
            "params": params,
            "frames": frames,
            "samples": args.samples,
            "scale": args.scale,
            "engine": args.engine,
            "gpu": args.gpu,
            "transparent": args.transparent,
            "out_dir": str(out_dir),
            "prefix": "frame_",
        }
        print(f"◈ previewing {len(frames)} keyframe(s) of {scene_dir.name} "
              f"({args.samples} samples, scale {args.scale:g}) …")
        run_blender_scene(job, verbose=args.verbose)
        rendered = sorted(out_dir.glob("frame_*.png"))
        if args.contact_sheet:
            sheet = stitch_contact_sheet(rendered, args.contact_sheet, cols=args.cols)
            B.report(sheet, f"{len(rendered)} keyframes")
        else:
            for p in rendered:
                B.report(p)
        return 0
    finally:
        if cleanup:
            shutil.rmtree(out_dir, ignore_errors=True)


def build_render_ffmpeg_cmd(ffmpeg, frames_dir, stem, fps, frame_start, frame_end,
                            dst, transparent=False):
    """Build the FFmpeg command to assemble rendered frames, capped to exact frame count."""
    frame_count = frame_end - frame_start + 1
    if frame_count <= 0:
        B.die(f"--end ({frame_end}) must be >= --start ({frame_start})")
    pattern = str(Path(frames_dir) / f"{stem}_%04d.png")
    dst_path = Path(dst)
    if dst_path.suffix.lower() == ".mov" and transparent:
        enc = ["-c:v", "prores_ks", "-profile:v", "4444", "-pix_fmt", "yuva444p10le", "-vendor", "apl0"]
    elif dst_path.suffix.lower() == ".webm" and transparent:
        enc = ["-c:v", "libvpx-vp9", "-b:v", "0", "-crf", "26", "-pix_fmt", "yuva420p"]
    else:
        enc = ["-vf", "scale=out_range=tv:out_color_matrix=bt709",
               "-color_range", "tv", "-colorspace", "bt709",
               "-color_primaries", "bt709", "-color_trc", "bt709",
               "-c:v", "libx264", "-preset", "medium", "-crf", "16",
               "-pix_fmt", "yuv420p", "-movflags", "+faststart"]
    return [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
        "-framerate", str(fps), "-start_number", str(frame_start),
        "-i", pattern, "-frames:v", str(frame_count), *enc, str(dst_path),
    ]


def cmd_render(args):
    scene_dir = Path(args.scene).resolve()
    if not (scene_dir / "main.py").is_file():
        B.die(f"missing {scene_dir / 'main.py'}")
    params = load_params(scene_dir, args.set)
    dst = Path(args.output).resolve()
    dst.parent.mkdir(parents=True, exist_ok=True)
    fps = int(args.fps or params.get("fps", 30))
    frame_start = int(args.start or 1)
    frame_end = int(args.end or params.get("frames", 90))
    if frame_end < frame_start:
        B.die(f"--end ({frame_end}) must be >= --start ({frame_start})")

    staging = Path(tempfile.mkdtemp(prefix="cs-scene-render-"))
    frames_dir = dst.parent / f"{dst.stem}-frames" if args.keep_frames else staging
    frames_dir.mkdir(parents=True, exist_ok=True)
    try:
        job = {
            "scene_dir": str(scene_dir),
            "params": params,
            "frame_start": frame_start,
            "frame_end": frame_end,
            "fps": fps,
            "samples": args.samples,
            "scale": args.scale,
            "engine": args.engine,
            "gpu": args.gpu,
            "transparent": args.transparent,
            "out_dir": str(frames_dir),
            "prefix": f"{dst.stem}_",
        }
        print(f"◈ rendering {scene_dir.name} frames {frame_start}..{frame_end} "
              f"({args.engine}, {args.samples} samples) → {dst.name}")
        run_blender_scene(job, verbose=args.verbose)

        ffmpeg = hostenv.ffmpeg_bin("ffmpeg") or B.die(hostenv.ffmpeg_install_hint())
        cmd = build_render_ffmpeg_cmd(
            ffmpeg, frames_dir, dst.stem, fps, frame_start, frame_end,
            dst, transparent=args.transparent)
        subprocess.run(cmd, check=True)
        B.report(dst, f"{frame_end - frame_start + 1} frames @{fps}fps")
        return 0
    finally:
        if not args.keep_frames:
            shutil.rmtree(staging, ignore_errors=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_sc = sub.add_parser("scaffold", help="create a modular procedural bpy scene folder")
    p_sc.add_argument("-o", "--output", required=True)
    p_sc.add_argument("--width", type=int, default=1920)
    p_sc.add_argument("--height", type=int, default=1080)
    p_sc.add_argument("--fps", type=int, default=30)
    p_sc.add_argument("--frames", type=int, default=90)
    p_sc.add_argument("--brand", default=None)
    p_sc.add_argument("--mode", default="dark", choices=["dark", "light"])
    p_sc.set_defaults(func=cmd_scaffold)

    p_pr = sub.add_parser("preview", help="fast denoised keyframe render + contact sheet")
    p_pr.add_argument("-s", "--scene", required=True, help="scene directory containing main.py")
    p_pr.add_argument("--frames", default="1,30,60,90")
    p_pr.add_argument("--samples", type=int, default=16)
    p_pr.add_argument("--scale", type=float, default=0.35)
    p_pr.add_argument("--engine", default="cycles", choices=["cycles", "eevee"])
    p_pr.add_argument("--gpu", action="store_true")
    p_pr.add_argument("--transparent", action="store_true")
    p_pr.add_argument("--contact-sheet", help="output contact-sheet PNG")
    p_pr.add_argument("--cols", type=int, default=2)
    p_pr.add_argument("--out-dir", help="keep individual preview PNGs here")
    p_pr.add_argument("--set", action="append", default=[], metavar="KEY=VALUE")
    p_pr.add_argument("-v", "--verbose", action="store_true")
    p_pr.set_defaults(func=cmd_preview)

    p_rn = sub.add_parser("render", help="full Cycles render -> MP4 / ProRes-alpha MOV")
    p_rn.add_argument("-s", "--scene", required=True)
    p_rn.add_argument("-o", "--output", required=True)
    p_rn.add_argument("--start", type=int)
    p_rn.add_argument("--end", type=int)
    p_rn.add_argument("--fps", type=int)
    p_rn.add_argument("--samples", type=int, default=96)
    p_rn.add_argument("--scale", type=float, default=1.0)
    p_rn.add_argument("--engine", default="cycles", choices=["cycles", "eevee"])
    p_rn.add_argument("--gpu", action="store_true")
    p_rn.add_argument("--transparent", action="store_true")
    p_rn.add_argument("--keep-frames", action="store_true")
    p_rn.add_argument("--set", action="append", default=[], metavar="KEY=VALUE")
    p_rn.add_argument("-v", "--verbose", action="store_true")
    p_rn.set_defaults(func=cmd_render)

    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
