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

"""Generate and iteratively edit 48kHz stereo music with Lyria 4 / 3.5 / 002.

    python3 music.py -p "warm lo-fi beat, mellow rhodes, soft vinyl crackle" -o out/bed.wav
    python3 music.py -p "bright launch track, crisp drums, 118 bpm" -o out/reel.wav --duration 60
    python3 music.py -p "match this album art mood" --image cover.png -o out/mood.wav
    python3 music.py -p "short energetic logo sting" --duration 15 -o out/sting.wav
    python3 music.py -p "keep the groove, bring up acoustic guitar" --ref instrumental.wav -o out/v2.wav
    python3 music.py -p "make the chorus punchier" --edit-from <interaction_id> -o out/v3.wav

Model routing (Dec 2026):
  - `lyria-4` (default): full 45s-5min 48kHz stereo songs in one call, optional
    purely instrumental audio reference (`--ref`), and multi-turn iterative
    section/stem edits (`--edit-from`).
  - `lyria-3.5`: auto-selected when `--image` is provided (Lyria 4 does not
    accept image inputs).
  - `lyria-3-clip-preview`: auto-selected for short `<=30s` stingers/clips.
  - `lyria-002`: Vertex `:predict` legacy fallback (32.7s crossfaded chunks).
"""

import argparse
import base64
import math
import mimetypes
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import genailib as G  # noqa: E402

DEFAULT_MODEL = "lyria-4"
LYRIA_4 = "lyria-4"
LYRIA_35 = "lyria-3.5"
LYRIA_CLIP = "lyria-3-clip-preview"
LYRIA_LEGACY = "lyria-002"

CLIP_SECONDS = 32.7
CROSSFADE = 2.0


SUPPORTED_CODECS = {
    ".wav": ["-c:a", "pcm_s24le"],
    ".flac": ["-c:a", "flac"],
    ".mp3": ["-c:a", "libmp3lame", "-b:a", "192k"],
    ".m4a": ["-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart"],
    ".opus": ["-c:a", "libopus", "-b:a", "128k"],
}


def choose_model(requested=None, duration_s=None, has_image=False, has_ref=False, edit_from=None):
    """Select the optimal Lyria model for the request (pure function, unit-tested)."""
    if requested and requested != "auto":
        return requested
    if has_image:
        return LYRIA_35
    if has_ref or edit_from:
        return LYRIA_4
    if duration_s is not None and duration_s <= 30.0:
        return LYRIA_CLIP
    return LYRIA_4


def validate_request(model, backend="auto", duration_s=None, has_image=False,
                     has_ref=False, edit_from=None, output_suffix=None):
    """Validate model/option compatibility before making any paid API request.

    Returns an error string if invalid, or None if valid.
    """
    if output_suffix is not None and output_suffix.lower() not in SUPPORTED_CODECS:
        return (f"unsupported audio format '{output_suffix}'. Use one of: "
                f"{', '.join(sorted(SUPPORTED_CODECS))}")
    if duration_s is not None and duration_s <= 0:
        return f"--duration must be positive, got {duration_s}"
    if has_image and (has_ref or edit_from):
        return ("--image (Lyria 3.5) cannot be combined with --ref or --edit-from "
                "(Lyria 4 only)")
    if model == LYRIA_LEGACY:
        if backend == "aistudio":
            return f"{LYRIA_LEGACY} is Vertex-only and cannot run with --backend aistudio"
        if has_image or has_ref or edit_from:
            return f"{LYRIA_LEGACY} does not support --image, --ref, or --edit-from"
    elif model == LYRIA_4:
        if has_image:
            return f"{LYRIA_4} does not support --image; use {LYRIA_35} or --model auto"
    elif model == LYRIA_35:
        if has_ref or edit_from:
            return f"{LYRIA_35} does not support --ref or --edit-from; use {LYRIA_4}"
    elif model == LYRIA_CLIP:
        if has_image or has_ref or edit_from:
            return f"{LYRIA_CLIP} does not support --image, --ref, or --edit-from"
    return None


def ffmpeg():
    binary = G.hostenv.ffmpeg_bin("ffmpeg") or shutil.which("ffmpeg")
    if not binary:
        G.die("ffmpeg not found. " + G.hostenv.package_hint("ffmpeg"))
    return binary


def duration(path):
    ffprobe = G.hostenv.ffmpeg_bin("ffprobe") or shutil.which("ffprobe") or "ffprobe"
    out = subprocess.run(
        [ffprobe, "-v", "error", "-show_entries",
         "format=duration", "-of", "default=nw=1:nk=1", str(path)],
        capture_output=True, text=True)
    try:
        return float(out.stdout.strip())
    except ValueError:
        G.die(f"could not read a duration from {path}")


def _extract_audio_bytes(obj):
    """Pull raw audio bytes from a Lyria Interactions API or generateContent response."""
    audio = getattr(obj, "output_audio", None)
    if audio is not None:
        data = getattr(audio, "data", None)
        if data:
            return base64.b64decode(data) if isinstance(data, str) else data
    for output in getattr(obj, "outputs", None) or []:
        if getattr(output, "type", "") == "audio" and getattr(output, "data", None):
            data = output.data
            return base64.b64decode(data) if isinstance(data, str) else data
    for part in getattr(obj, "parts", None) or []:
        blob = getattr(part, "inline_data", None)
        if blob and blob.data and (getattr(blob, "mime_type", "") or "").startswith("audio/"):
            return blob.data
    for cand in getattr(obj, "candidates", None) or []:
        content = getattr(cand, "content", None)
        for part in getattr(content, "parts", None) or []:
            blob = getattr(part, "inline_data", None)
            if blob and blob.data and (getattr(blob, "mime_type", "") or "").startswith("audio/"):
                return blob.data
    return None


def generate_modern(prompt, model, negative=None, image_path=None, ref_audio=None,
                    edit_from=None, duration_s=None, prefer="auto", timeout=300):
    """Call Lyria 4 / 3.5 / 3-clip via the Interactions API (v1beta)."""
    full_prompt = prompt
    if duration_s:
        full_prompt += f"\nTarget duration: approximately {int(round(duration_s))} seconds."
    if negative:
        full_prompt += f"\nAvoid: {negative}."

    parts = [{"type": "text", "text": full_prompt}]
    if image_path:
        mime = mimetypes.guess_type(str(image_path))[0] or "image/png"
        parts.insert(0, {
            "type": "image",
            "data": base64.b64encode(Path(image_path).read_bytes()).decode(),
            "mime_type": mime,
        })
    if ref_audio:
        mime = mimetypes.guess_type(str(ref_audio))[0] or "audio/wav"
        if mime == "audio/x-wav":
            mime = "audio/wav"
        parts.insert(0, {
            "type": "audio",
            "data": base64.b64encode(Path(ref_audio).read_bytes()).decode(),
            "mime_type": mime,
        })

    def call(client, name):
        kwargs = {
            "model": name,
            "input": parts,
            "timeout": timeout,
            "response_format": {"type": "audio", "mime_type": "audio/wav"},
        }
        if edit_from:
            kwargs["previous_interaction_id"] = edit_from
        interaction = client.interactions.create(**kwargs)
        data = _extract_audio_bytes(interaction)
        if not data:
            return None
        return data, getattr(interaction, "id", None)

    chain = [model]
    if model == LYRIA_4 and not ref_audio and not edit_from:
        chain.append(LYRIA_35)
    (data, interaction_id), used, backend = G.attempt(chain, call, prefer=prefer)
    return data, interaction_id, used, backend


def generate_clip_legacy(prompt, negative, seed, model=LYRIA_LEGACY):
    """One lyria-002 clip as raw WAV bytes via Vertex :predict."""
    instance = {"prompt": prompt}
    if negative:
        instance["negative_prompt"] = negative
    if seed is not None:
        instance["seed"] = seed

    response = G.vertex_predict(model, {"instances": [instance],
                                        "parameters": {"sample_count": 1}})
    predictions = response.get("predictions") or []
    if not predictions:
        G.die(f"{model} returned no audio. The prompt may have been filtered — "
              "Lyria refuses artist names, song titles and lyrics.")
    encoded = predictions[0].get("bytesBase64Encoded")
    if not encoded:
        G.die(f"{model} returned a prediction with no audio payload: "
              f"{sorted(predictions[0])}")
    return base64.b64decode(encoded)


def stitch(clips, target_seconds, dst):
    """Crossfade clips into one file of at most `target_seconds`."""
    args = []
    for clip in clips:
        args += ["-i", str(clip)]

    if len(clips) == 1:
        chain = "[0:a]anull[mix]"
    else:
        steps, label = [], "[0:a]"
        for index in range(1, len(clips)):
            out = "[mix]" if index == len(clips) - 1 else f"[x{index}]"
            steps.append(f"{label}[{index}:a]"
                         f"acrossfade=d={CROSSFADE}:c1=tri:c2=tri{out}")
            label = out
        chain = ";".join(steps)

    fade_start = max(0.0, target_seconds - 3.0)
    chain += (f";[mix]atrim=0:{target_seconds:.3f},asetpts=N/SR/TB,"
              f"afade=t=out:st={fade_start:.3f}:d=3[out]")

    subprocess.run([ffmpeg(), "-hide_banner", "-loglevel", "error", "-nostdin",
                    "-y", *args, "-filter_complex", chain, "-map", "[out]",
                    "-ar", "48000", "-c:a", "pcm_s24le", str(dst)], check=True)


def encode(src, dst):
    """Copy or transcode the WAV to whatever the caller asked for."""
    suffix = dst.suffix.lower()
    if suffix not in SUPPORTED_CODECS:
        G.die(f"unsupported audio format '{suffix}'. Use one of: "
              f"{', '.join(sorted(SUPPORTED_CODECS))}")
    subprocess.run([ffmpeg(), "-hide_banner", "-loglevel", "error", "-nostdin",
                    "-y", "-i", str(src), "-ar", "48000", *SUPPORTED_CODECS[suffix],
                    str(dst)], check=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--prompt", "-p", required=True,
                    help="instruments, mood and tempo — not artists or songs")
    ap.add_argument("--output", "-o", required=True)
    ap.add_argument("--duration", "-d", type=float,
                    help="target seconds (Lyria 4: 45-300s in one call; <=30s uses lyria-3-clip)")
    ap.add_argument("--image", "-i",
                    help="reference image for image-to-music (routes to lyria-3.5)")
    ap.add_argument("--ref",
                    help="purely instrumental WAV/MP3 style reference (Lyria 4)")
    ap.add_argument("--edit-from",
                    help="previous Lyria 4 interaction ID for multi-turn stem/section editing")
    ap.add_argument("--negative", help="what must not be in it")
    ap.add_argument("--seed", type=int,
                    help="fixed seed (lyria-002 legacy mode)")
    ap.add_argument("--model", default="auto",
                    help="auto (default: lyria-4 / 3.5 / 3-clip), lyria-4, lyria-3.5, lyria-3-clip-preview, or lyria-002")
    ap.add_argument("--backend", default="auto", choices=["auto", "vertex", "aistudio"])
    ap.add_argument("--timeout", type=int, default=300)
    args = ap.parse_args()

    for label, p in (("--image", args.image), ("--ref", args.ref)):
        if p and not Path(p).is_file():
            G.die(f"{label} not found: {p}")

    model = choose_model(args.model, args.duration, bool(args.image),
                         bool(args.ref), args.edit_from)
    err = validate_request(
        model, backend=args.backend, duration_s=args.duration,
        has_image=bool(args.image), has_ref=bool(args.ref),
        edit_from=args.edit_from, output_suffix=Path(args.output).suffix)
    if err:
        G.die(err)
    out = G.prepare(args.output)

    staging = Path(tempfile.mkdtemp(prefix="cs-lyria-"))
    try:
        if model != LYRIA_LEGACY:
            print(f"◈ music → {out.name}  {G.DIM}({model}"
                  f"{f', ~{args.duration:.0f}s' if args.duration else ''}){G.RESET}")
            generated = None
            try:
                generated = generate_modern(
                    args.prompt, model, negative=args.negative,
                    image_path=args.image, ref_audio=args.ref,
                    edit_from=args.edit_from, duration_s=args.duration,
                    prefer=args.backend, timeout=args.timeout)
            except SystemExit:
                # Fall back to Vertex lyria-002 only for a plain auto request:
                # never when AI Studio was asked for (lyria-002 is Vertex-only),
                # and never for inputs lyria-002 cannot honour.
                if (args.model != "auto" or args.backend == "aistudio"
                        or args.image or args.ref or args.edit_from):
                    raise
                G.warn("Lyria 4/3.5 unavailable — falling back to Vertex lyria-002")
                model = LYRIA_LEGACY
            if generated is not None:
                # Post-processing errors (encode, trim) surface as themselves;
                # they are not a reason to generate again on another model.
                data, interaction_id, used, backend = generated
                raw = staging / "song.wav"
                raw.write_bytes(data)
                actual_dur = duration(raw)
                if args.duration and actual_dur > args.duration + 1.0:
                    trimmed = staging / "trimmed.wav"
                    stitch([raw], args.duration, trimmed)
                    raw = trimmed
                elif args.duration and actual_dur < args.duration - 2.0:
                    G.warn(f"asked for {args.duration:.0f}s but {used} returned "
                           f"{actual_dur:.1f}s — keeping what was returned")
                encode(raw, out)
                sidecar = G.provenance(out, args.prompt, used, backend)
                if interaction_id:
                    with sidecar.open("a", encoding="utf-8") as fh:
                        fh.write(f"interaction-id: {interaction_id}\n")
                G.report(out, f"{duration(out):.1f}s, 48kHz stereo ({backend}/{used})")
                if interaction_id:
                    print(f"  {G.DIM}edit next turn: --edit-from {interaction_id}{G.RESET}")
                print(f"  {G.DIM}not loudness-normalised — run it through "
                      f"/sound mix.py, which will duck and master it{G.RESET}")
                return 0

        target = args.duration or CLIP_SECONDS
        needed = max(1, math.ceil((target - CROSSFADE)
                                  / (CLIP_SECONDS - CROSSFADE)))
        print(f"◈ {needed} clip(s) → {out.name}  "
              f"{G.DIM}({target:.0f}s, {model}){G.RESET}")
        clips = []
        for index in range(needed):
            seed = None if args.seed is None else args.seed + index
            data = generate_clip_legacy(args.prompt, args.negative, seed, model)
            clip = staging / f"clip{index:02d}.wav"
            clip.write_bytes(data)
            clips.append(clip)
            print(f"  {G.DIM}clip {index + 1}/{needed}: {duration(clip):.1f}s{G.RESET}")

        available = sum(duration(c) for c in clips) - CROSSFADE * (len(clips) - 1)
        if target > available + 0.5:
            G.warn(f"asked for {target:.0f}s but the clips only cover "
                   f"{available:.0f}s — writing what there is")
            target = available

        stitched = staging / "stitched.wav"
        stitch(clips, min(target, available), stitched)
        encode(stitched, out)
        G.provenance(out, args.prompt, model, "vertex")
        G.report(out, f"{duration(out):.1f}s, 48kHz stereo")
        print(f"  {G.DIM}not loudness-normalised — run it through "
              f"/sound mix.py, which will duck and master it{G.RESET}")
        return 0
    finally:
        shutil.rmtree(staging, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
