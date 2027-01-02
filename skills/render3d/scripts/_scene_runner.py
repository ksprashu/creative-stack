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

"""Runs INSIDE Blender's Python interpreter. Never import repo modules here.

Reads `$CREATIVE_STACK_SCENE_JOB` JSON, imports `main.py` from `scene_dir`,
calls `build(params)`, configures Cycles (with optional GPU auto-enable and
OpenImageDenoise + AgX color management), and renders either a discrete list
of preview keyframes or a full animation range.
"""

import importlib
import json
import os
import sys
from pathlib import Path

import bpy


def say(msg):
    print(f"CS: {msg}", flush=True)


def enable_gpu_cycles(scene):
    """Best-effort Cycles GPU enable across macOS (METAL) and Linux (OPTIX/CUDA/HIP)."""
    try:
        prefs = bpy.context.preferences.addons["cycles"].preferences
    except KeyError:
        return "CPU"
    for backend in ("METAL", "OPTIX", "CUDA", "HIP", "ONEAPI"):
        try:
            prefs.compute_device_type = backend
            prefs.get_devices()
            gpus = [d for d in prefs.devices if d.type != "CPU"]
            if gpus:
                for dev in prefs.devices:
                    dev.use = dev.type != "CPU"
                scene.cycles.device = "GPU"
                return backend
        except Exception:  # noqa: BLE001 - try next backend
            continue
    scene.cycles.device = "CPU"
    return "CPU"


def main():
    job = json.loads(os.environ.get("CREATIVE_STACK_SCENE_JOB", "{}"))
    scene_dir = Path(job["scene_dir"]).resolve()
    params = job.get("params") or {}

    bpy.ops.wm.read_factory_settings(use_empty=True)
    if str(scene_dir) not in sys.path:
        sys.path.insert(0, str(scene_dir))

    mod = importlib.import_module("main")
    if not hasattr(mod, "build"):
        raise RuntimeError(f"{scene_dir / 'main.py'} must define build(params)")
    mod.build(params)

    scene = bpy.context.scene
    engine = job.get("engine", "cycles").lower()
    if engine == "eevee":
        scene.render.engine = (
            "BLENDER_EEVEE_NEXT" if bpy.app.version >= (4, 2, 0) else "BLENDER_EEVEE"
        )
    else:
        scene.render.engine = "CYCLES"
        scene.cycles.samples = int(job.get("samples", 64))
        scene.cycles.use_denoising = True
        if job.get("gpu"):
            used = enable_gpu_cycles(scene)
            say(f"cycles device: {used}")
        else:
            scene.cycles.device = "CPU"

    width = int(job.get("width", params.get("width", 1920)))
    height = int(job.get("height", params.get("height", 1080)))
    scale = float(job.get("scale", 1.0))
    scene.render.resolution_x = max(64, int(round(width * scale)) & ~1)
    scene.render.resolution_y = max(64, int(round(height * scale)) & ~1)
    scene.render.resolution_percentage = 100
    scene.render.fps = int(job.get("fps", params.get("fps", 30)))
    scene.render.film_transparent = bool(job.get("transparent", False))
    scene.render.image_settings.file_format = "PNG"
    scene.render.image_settings.color_mode = "RGBA" if job.get("transparent") else "RGB"
    try:
        scene.view_settings.view_transform = "AgX"
    except Exception:  # noqa: BLE001 - Blender <4.0 uses Filmic
        pass

    out_dir = Path(job["out_dir"]).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    prefix = job.get("prefix", "frame_")

    frames = job.get("frames")
    if frames:
        for frame in frames:
            scene.frame_set(int(frame))
            scene.render.filepath = str(out_dir / f"{prefix}{int(frame):04d}.png")
            bpy.ops.render.render(write_still=True)
            say(f"rendered frame {int(frame)}")
    else:
        scene.frame_start = int(job.get("frame_start", 1))
        scene.frame_end = int(job.get("frame_end", params.get("frames", 90)))
        scene.render.filepath = str(out_dir / prefix)
        bpy.ops.render.render(animation=True)
        say(f"rendered frames {scene.frame_start}-{scene.frame_end}")


if __name__ == "__main__":
    main()
