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

"""Generate a short video clip from a prompt, or animate keyframes, with Gemini Omni 1.2 or Veo 3.1.

    python3 video.py -p "slow dolly across a developer desk at dawn" -o out/b-roll.mp4
    python3 video.py -p "the logo assembles from its parts" -i logo.png -o out/sting.mp4
    python3 video.py -p "smooth transition" -i start.png --end-image end.png -o out/morph.mp4
    python3 video.py -p "abstract data flowing" -o out/loop.mp4 --ar 9:16 --duration 12 --fast

Gemini Omni Flash 1.2 (`gemini-omni-1.2-flash`, GA Dec 2026) leads: up to 15s
clips, 720p/1080p/4K, native audio, keyframe interpolation, video extension, and
character consistency. Veo 3.1 GA stays as the fallback and for exact first/last
frame control (`--veo`).
"""

import argparse
import base64
import contextlib
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import genailib as G  # noqa: E402

# Quality first. `--fast` reorders Veo fallbacks without dropping Omni 1.2.
# Omni 1.2 Flash (GA Dec 2026) replaces Omni 1.1 Flash; 1.1 stays as fallback.
# Veo 3.1 Preview and Veo 3.0 were retired; only GA Veo 3.1 remains.
OMNI_SEQUENCE = [
    "gemini-omni-1.2-flash",
    "gemini-omni-1.1-flash",
    "gemini-omni-1.1-flash-preview",
]
VEO_SEQUENCE = [
    "veo-3.1-generate-001",
    "veo-3.1-fast-generate-001",
    "veo-3.1-lite-generate-001",
]
MODEL_SEQUENCE = OMNI_SEQUENCE + VEO_SEQUENCE
FAST_FIRST = ["veo-3.1-fast-generate-001", "veo-3.1-lite-generate-001"]

ASPECTS = ["16:9", "9:16"]
RESOLUTIONS = ["720p", "1080p", "4k"]
POLL_SECONDS = 10


def _mime_ok(path):
    suffix = Path(path).suffix.lower()
    return {".png": "image/png", ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg", ".webp": "image/webp"}.get(suffix)


def omni_call(args, prompt, client, model):
    """One Omni clip via the Interactions API — synchronous, no polling."""
    text = (f"{prompt}\n\nLength: {args.duration} seconds."
            + (f" Avoid: {args.negative}." if args.negative else "")
            + (" Use the first attached image as the opening frame."
               if args.image else "")
            + (" Interpolate smoothly to end on the final attached image."
               if args.end_image else ""))
    parts = [{"type": "text", "text": text}]
    if args.end_image:
        parts.insert(0, {"type": "image",
                         "data": base64.b64encode(Path(args.end_image).read_bytes()).decode(),
                         "mime_type": _mime_ok(args.end_image)})
    if args.image:
        parts.insert(0, {"type": "image",
                         "data": base64.b64encode(Path(args.image).read_bytes()).decode(),
                         "mime_type": _mime_ok(args.image)})
    response_format = {"type": "video", "aspect_ratio": args.ar,
                       "resolution": args.resolution}
    if not client.vertexai:
        response_format["delivery"] = "uri"
    interaction = client.interactions.create(
        model=model, input=parts, timeout=args.timeout,
        response_format=response_format)
    video = getattr(interaction, "output_video", None)
    if video is None:
        return None
    if getattr(video, "data", None):
        data = video.data
        return base64.b64decode(data) if isinstance(data, str) else data
    uri = getattr(video, "uri", None)
    if not uri:
        return None
    if client.vertexai:
        G.warn(f"{model} returned {uri} rather than bytes — not fetched")
        return None
    return fetch_file(client, uri, args.timeout)


def fetch_file(client, uri, timeout):
    """Wait for a Files API video to go ACTIVE, download it, then delete it."""
    name = f"files/{uri.rstrip('/').split('/')[-1].split(':')[0]}"
    started = time.time()
    try:
        while True:
            info = client.files.get(name=name)
            state = info.state.name if info.state else None
            if state == "ACTIVE":
                return client.files.download(file=uri)
            if state == "FAILED":
                G.warn(f"{name} failed processing")
                return None
            if time.time() - started > timeout:
                G.warn(f"{name} still {state} after {timeout}s — giving up")
                return None
            time.sleep(POLL_SECONDS / 2)
    finally:
        with contextlib.suppress(Exception):
            client.files.delete(name=name)


def strip_audio(path):
    """Omni always scores its clips; --no-audio has to be done afterwards."""
    sys.path.insert(0, str(G.REPO_ROOT / "skills/vidkit/scripts"))
    import vidlib  # noqa: PLC0415
    silent = path.with_name(f".{path.stem}-silent{path.suffix}")
    subprocess.run([vidlib.need("ffmpeg"), "-v", "error", "-y", "-i", str(path),
                    "-c:v", "copy", "-an", str(silent)], check=True)
    silent.replace(path)


OMNI_DURATION_RANGE = (3, 15)
VEO_DURATION_RANGE = (4, 8)


def _supports_duration(model, duration_s):
    lo, hi = (OMNI_DURATION_RANGE if model.startswith("gemini-omni")
              else VEO_DURATION_RANGE)
    return lo <= duration_s <= hi


def generate(args, prompt):
    """One clip: Omni 1.2 in a single call, or a Veo 3.1 operation polled."""
    _, types = G.load_genai()
    chain = models(args)

    source_image = None
    if args.image:
        mime = _mime_ok(args.image)
        if not mime:
            G.die(f"--image must be PNG, JPEG or WebP, got {args.image}")
        source_image = types.Image(image_bytes=Path(args.image).read_bytes(),
                                   mime_type=mime)

    last_frame = None
    if args.end_image:
        mime = _mime_ok(args.end_image)
        if not mime:
            G.die(f"--end-image must be PNG, JPEG or WebP, got {args.end_image}")
        last_frame = types.Image(image_bytes=Path(args.end_image).read_bytes(),
                                 mime_type=mime)

    veo_config = None
    if any(not m.startswith("gemini-omni") for m in chain):
        cfg_kwargs = {
            "number_of_videos": 1,
            "aspect_ratio": args.ar,
            "resolution": args.resolution,
            "duration_seconds": args.duration,
            "generate_audio": not args.no_audio,
        }
        if args.negative:
            cfg_kwargs["negative_prompt"] = args.negative
        if args.seed is not None:
            cfg_kwargs["seed"] = args.seed
        if last_frame is not None:
            cfg_kwargs["last_frame"] = last_frame
        veo_config = types.GenerateVideosConfig(**cfg_kwargs)

    def call(client, model):
        if model.startswith("gemini-omni"):
            return omni_call(args, prompt, client, model)
        operation = client.models.generate_videos(
            model=model,
            source=types.GenerateVideosSource(prompt=prompt,
                                              image=source_image),
            config=veo_config)
        started = time.time()
        while not operation.done:
            if time.time() - started > args.timeout:
                G.warn(f"{model} still running after {args.timeout}s — giving up")
                return None
            time.sleep(POLL_SECONDS)
            operation = client.operations.get(operation)
            print(f"    {G.DIM}{time.time() - started:.0f}s…{G.RESET}",
                  end="\r", flush=True)
        print(" " * 24, end="\r")

        response = operation.response
        if response is None:
            G.warn(f"{model}: {getattr(operation, 'error', 'no response')}")
            return None
        clips = getattr(response, "generated_videos", None) or []
        if not clips:
            filtered = getattr(response, "rai_media_filtered_count", 0)
            reasons = getattr(response, "rai_media_filtered_reasons", None)
            if filtered:
                G.warn(f"{model} filtered {filtered} clip(s): "
                       f"{reasons or 'no reason given'}")
            return None
        return clips[0].video.video_bytes

    return G.attempt(chain, call, prefer=args.backend, retries=0)


def models(args):
    sequence = VEO_SEQUENCE if args.veo else MODEL_SEQUENCE
    if args.model:
        if not _supports_duration(args.model, args.duration):
            lo, hi = (OMNI_DURATION_RANGE if args.model.startswith("gemini-omni")
                      else VEO_DURATION_RANGE)
            G.die(f"{args.model} supports {lo}-{hi}s clips, got --duration {args.duration}")
        candidates = G.chain_for(args.model, sequence)
    elif args.fast:
        head = ([] if args.veo else OMNI_SEQUENCE) + FAST_FIRST
        candidates = head + [m for m in sequence if m not in head]
    else:
        candidates = list(sequence)

    compatible = [m for m in candidates if _supports_duration(m, args.duration)]
    if not compatible:
        if args.veo:
            lo, hi = VEO_DURATION_RANGE
            G.die(f"--veo supports {lo}-{hi}s clips, got --duration {args.duration}")
        lo, hi = OMNI_DURATION_RANGE
        G.die(f"no video model supports --duration {args.duration}s "
              f"(Omni 1.2: {lo}-{hi}s, Veo 3.1: {VEO_DURATION_RANGE[0]}-{VEO_DURATION_RANGE[1]}s)")
    return compatible


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--prompt", "-p", required=True)
    ap.add_argument("--output", "-o", required=True, help="MP4 to write")
    ap.add_argument("--image", "-i",
                    help="a still to animate — exact first frame on Veo, "
                         "keyframe/reference on Omni")
    ap.add_argument("--end-image",
                    help="target final frame for keyframe interpolation")
    ap.add_argument("--ar", default="16:9", choices=ASPECTS)
    ap.add_argument("--resolution", default="1080p", choices=RESOLUTIONS)
    ap.add_argument("--duration", type=int, default=8,
                    help="seconds of clip (Omni 1.2: 3-15s, Veo 3.1: 4-8s)")
    ap.add_argument("--count", "-n", type=int, default=1,
                    help="how many takes; each is a separate job")
    ap.add_argument("--negative", help="what must not appear")
    ap.add_argument("--seed", type=int)
    ap.add_argument("--no-audio", action="store_true",
                    help="silent clip — use when /sound will score it anyway")
    ap.add_argument("--fast", action="store_true",
                    help="prefer fast variants (quicker, cheaper)")
    ap.add_argument("--veo", action="store_true",
                    help="Veo 3.1 only — for exact first/last frame lock")
    ap.add_argument("--model", help="pin the primary model")
    ap.add_argument("--timeout", type=int, default=600,
                    help="seconds to wait for one clip before moving on")
    ap.add_argument("--backend", default="auto",
                    choices=["auto", "vertex", "aistudio"])
    ap.add_argument("--brand", help="brand profile, e.g. google")
    ap.add_argument("--scheme", default="light", choices=["light", "dark"])
    ap.add_argument("--style", help="extra style note folded into the prompt")
    args = ap.parse_args()

    for label, p in (("--image", args.image), ("--end-image", args.end_image)):
        if p and not Path(p).is_file():
            G.die(f"{label} not found: {p}")
    # Validate model/duration compatibility before opening backends or preparing output.
    models(args)
    G.backends(args.backend)

    prompt = G.apply_brand(args.prompt, args.brand, args.scheme, args.style)
    out = G.prepare(args.output)
    if out.suffix.lower() != ".mp4":
        out = out.with_suffix(".mp4")

    print(f"◈ {args.count} clip(s) → {out.name}  "
          f"{G.DIM}({args.ar}, {args.resolution}, {args.duration}s"
          f"{', from ' + Path(args.image).name if args.image else ''})"
          f"{G.RESET}")

    for index in range(args.count):
        target = (out if args.count == 1
                  else out.with_name(f"{out.stem}-{index + 1}{out.suffix}"))
        data, model, backend = generate(args, prompt)
        target.write_bytes(data)
        if args.no_audio and model.startswith("gemini-omni"):
            strip_audio(target)
        G.provenance(target, prompt, model, backend)
        G.report(target, f"{backend}/{model}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
