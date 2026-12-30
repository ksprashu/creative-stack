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

"""Generate a short video clip from a prompt, or animate a still, with Gemini Omni or Veo.

    python3 video.py -p "slow dolly across a developer desk at dawn" -o out/b-roll.mp4
    python3 video.py -p "the logo assembles from its parts" -i logo.png -o out/sting.mp4
    python3 video.py -p "abstract data flowing" -o out/loop.mp4 --ar 9:16 --fast

This is b-roll and title-card material, not the edit. Clips are a handful of
seconds long; `/vidkit` is what assembles them into something with a
narrative, and `/sound` is what scores them.

Generation is a long-running operation — a minute or two per clip, sometimes
four. The poll loop prints elapsed time so a stall is visibly a stall.
"""

import argparse
import base64
import contextlib
import json
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import genailib as G  # noqa: E402

# Quality first. `--fast` reorders this rather than replacing it, so a fast
# render that is refused still falls through to a slower model that works.
# Gemini Omni Flash leads: since its GA on 27 Aug 2026 the Gemini docs name it
# the default video model, ahead of Veo. It goes by two names because the
# backends disagree — AI Studio serves the GA `gemini-omni-1.1-flash`, while
# Vertex's Interactions API rejects that name with a 400 and serves only
# `-preview` (at `global`). Listing both costs one fast refusal per run.
#
# Veo stays as the fallback and as the pick for what Omni lacks: an exact
# first frame, scene extension, last-frame control. `--veo` skips Omni.
# Veo 2.0 is gone from the chain: no audio, visibly older, and shut down on
# the Gemini API in June 2026. The 3.0 pair stays only because Vertex still
# serves it; AI Studio retired it on the same date and will 404 through.
OMNI_SEQUENCE = ["gemini-omni-1.1-flash", "gemini-omni-1.1-flash-preview"]
VEO_SEQUENCE = [
    "veo-3.1-generate-001",
    "veo-3.1-fast-generate-001",
    "veo-3.1-lite-generate-001",
    "veo-3.0-generate-001",
    "veo-3.0-fast-generate-001",
]
MODEL_SEQUENCE = OMNI_SEQUENCE + VEO_SEQUENCE
FAST_FIRST = ["veo-3.1-fast-generate-001", "veo-3.1-lite-generate-001",
              "veo-3.0-fast-generate-001"]

# Veo and Omni both accept only these two. Anything else is silently letterboxed, which is
# worse than being told no.
ASPECTS = ["16:9", "9:16"]
POLL_SECONDS = 10


def _mime_ok(path):
    suffix = Path(path).suffix.lower()
    return {".png": "image/png", ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg", ".webp": "image/webp"}.get(suffix)


def omni_call(args, prompt, client, model):
    """One Omni clip via the Interactions API — synchronous, no polling.

    Omni has no duration, seed, audio or negative-prompt fields, so they go
    into the prompt or into post-processing. And it treats an image as a
    reference it may reinterpret, not as a guaranteed first frame; when that
    matters, `--veo` is the honest choice.
    """
    text = (f"{prompt}\n\nLength: {args.duration} seconds."
            + (f" Avoid: {args.negative}." if args.negative else "")
            + (" Use the attached image as the opening frame."
               if args.image else ""))
    parts = [{"type": "text", "text": text}]
    if args.image:
        parts.insert(0, {"type": "image",
                         "data": base64.b64encode(Path(args.image).read_bytes()).decode(),
                         "mime_type": _mime_ok(args.image)})
    # Inline delivery caps out at 4MB, which an 8s 1080p clip passes, so on
    # AI Studio ask for a Files API uri instead. Vertex has no Files API and
    # stays inline; a uri coming back from it anyway is handled below.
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
            state = info.state.name if info.state else None   # optional in the SDK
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
        with contextlib.suppress(Exception):    # files expire in 48h anyway
            client.files.delete(name=name)


def strip_audio(path):
    """Omni always scores its clips; --no-audio has to be done afterwards."""
    sys.path.insert(0, str(G.REPO_ROOT / "skills/vidkit/scripts"))
    import vidlib  # noqa: PLC0415
    silent = path.with_name(f".{path.stem}-silent{path.suffix}")
    subprocess.run([vidlib.need("ffmpeg"), "-v", "error", "-y", "-i", str(path),
                    "-c:v", "copy", "-an", str(silent)], check=True)
    silent.replace(path)


def resume_hint(job, target):
    return shlex.join(["python3", sys.argv[0], "--resume", str(job), "-o", str(target)])


def collect_veo(client, operation, timeout, job, target, *, resume=False):
    """Never let a poll or download failure enter the model fallback chain."""
    started = time.monotonic()
    hint = resume_hint(job, target)
    try:
        if resume:
            operation = client.operations.get(operation)
        while not operation.done:
            remaining = timeout - (time.monotonic() - started)
            if remaining <= 0:
                G.die(f"Veo still running after {timeout}s. Resume with: {hint}")
            time.sleep(min(POLL_SECONDS, remaining))
            operation = client.operations.get(operation)
            print(f"    {G.DIM}{time.monotonic() - started:.0f}s…{G.RESET}",
                  end="\r", flush=True)

        response = operation.response
        if getattr(operation, "error", None):
            G.die(f"Veo reported a failed operation. Check {job} before starting over.")
        clips = getattr(response, "generated_videos", None) or []
        if not clips:
            reasons = getattr(response, "rai_media_filtered_reasons", None)
            G.die(f"Veo returned no clips ({reasons or 'no reason given'}). Job: {job}")
        video = clips[0].video
        data = video.video_bytes
        if not data and not client.vertexai and video.uri:
            data = client.files.download(file=video)
        if not data:
            G.die(f"No video bytes returned. Resume with: {hint}")
        return data
    except Exception as exc:
        G.die(f"Veo retrieval failed ({type(exc).__name__}). Resume with: {hint}")


def resume_veo(job, target, timeout):
    try:
        saved = json.loads(job.read_text(encoding="utf-8"))
        backend, model, name = saved["backend"], saved["model"], saved["operation"]
        if (backend not in ("vertex", "aistudio") or not isinstance(model, str)
                or not model or not re.fullmatch(r"(?:[\w.-]+/)*operations/[\w-]+", name)
                or ".." in name.split("/") or "." in name.split("/")):
            raise ValueError
    except (OSError, KeyError, ValueError, TypeError):
        G.die(f"Invalid Veo job: {job}")
    _, types = G.load_genai()
    client = G.backends(backend)[0].client(model)
    operation = types.GenerateVideosOperation(name=name)
    data = collect_veo(client, operation, timeout, job, target, resume=True)
    return data, model, backend


def generate(args, prompt, job, target):
    """One clip: Omni in a single call, or a Veo operation polled to completion."""
    _, types = G.load_genai()

    source_image = None
    if args.image:
        mime = _mime_ok(args.image)
        if not mime:
            G.die(f"--image must be PNG, JPEG or WebP, got {args.image}")
        source_image = types.Image(image_bytes=Path(args.image).read_bytes(),
                                   mime_type=mime)

    config = types.GenerateVideosConfig(
        number_of_videos=1,
        aspect_ratio=args.ar,
        resolution=args.resolution,
        duration_seconds=args.duration,
        generate_audio=not args.no_audio,
        **({"negative_prompt": args.negative} if args.negative else {}),
        **({"seed": args.seed} if args.seed is not None else {}))

    def call(client, model):
        if model.startswith("gemini-omni"):
            return omni_call(args, prompt, client, model)
        # `source=` rather than prompt=/image=: the flat arguments are
        # deprecated in google-genai and will be removed, and the SDK warns
        # about it on every single call.
        operation = client.models.generate_videos(
            model=model,
            source=types.GenerateVideosSource(prompt=prompt,
                                              image=source_image),
            config=config)
        try:
            saved = {"backend": "vertex" if client.vertexai else "aistudio",
                     "model": model, "operation": operation.name}
            with job.open("x", encoding="utf-8") as stream:
                json.dump(saved, stream)
        except Exception:
            G.die(f"Could not save {job}. Do not resubmit. Veo operation: {operation.name}")
        return collect_veo(client, operation, args.timeout, job, target)

    return G.attempt(models(args), call, prefer=args.backend, retries=0)


def models(args):
    sequence = VEO_SEQUENCE if args.veo else MODEL_SEQUENCE
    if args.model:
        return G.chain_for(args.model, sequence)
    if args.fast:
        # Omni is already the quick one — a Flash model, one call, no queue —
        # so fast means "Omni, then the fast Veo variants".
        head = ([] if args.veo else OMNI_SEQUENCE) + FAST_FIRST
        return head + [m for m in sequence if m not in head]
    return list(sequence)


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    mode = ap.add_mutually_exclusive_group(required=True)
    mode.add_argument("--prompt", "-p")
    mode.add_argument("--resume", metavar="JOB", help="retrieve an existing Veo job without generating")
    ap.add_argument("--output", "-o", required=True, help="MP4 to write")
    ap.add_argument("--image", "-i",
                    help="a still to animate — the exact first frame on Veo, "
                         "a strong reference on Omni")
    ap.add_argument("--ar", default="16:9", choices=ASPECTS)
    ap.add_argument("--resolution", default="1080p",
                    choices=["720p", "1080p"])
    ap.add_argument("--duration", type=int, default=8,
                    help="seconds of clip (Omni 3-10, Veo 3 4-8)")
    ap.add_argument("--count", "-n", type=int, default=1,
                    help="how many takes; each is a separate long-running job")
    ap.add_argument("--negative", help="what must not appear")
    ap.add_argument("--seed", type=int)
    ap.add_argument("--no-audio", action="store_true",
                    help="silent clip — use when /sound will score it anyway")
    ap.add_argument("--fast", action="store_true",
                    help="prefer the fast Veo variants (quicker, cheaper, "
                         "less detailed)")
    ap.add_argument("--veo", action="store_true",
                    help="Veo only — for an exact first frame, or when Omni "
                         "is not enabled on the project")
    ap.add_argument("--model", help="pin the primary model")
    ap.add_argument("--timeout", type=int, default=600,
                    help="seconds to wait for one clip")
    ap.add_argument("--backend", default="auto",
                    choices=["auto", "vertex", "aistudio"])
    ap.add_argument("--brand", help="brand profile, e.g. google")
    ap.add_argument("--scheme", default="light", choices=["light", "dark"])
    ap.add_argument("--style", help="extra style note folded into the prompt")
    args = ap.parse_args()

    out = G.prepare(args.output)
    if out.suffix.lower() != ".mp4":
        out = out.with_suffix(".mp4")

    if args.resume:
        if args.count != 1 or args.backend != "auto":
            ap.error("--resume uses one job and its saved backend")
        job = Path(args.resume).expanduser()
        if job != Path(str(out) + ".job.json"):
            ap.error("--resume needs the job file belonging to --output")
        data, model, backend = resume_veo(job, out, args.timeout)
        out.write_bytes(data)
        G.provenance(out, "[resumed operation, prompt not stored]", model, backend)
        G.report(out, f"{backend}/{model}")
        job.unlink()
        return 0

    targets = [out if args.count == 1 else out.with_name(f"{out.stem}-{i + 1}{out.suffix}")
               for i in range(args.count)]
    for target in targets:
        job = Path(str(target) + ".job.json")
        if job.exists():
            G.die(f"Unfinished Veo job. Resume with: {resume_hint(job, target)}")
    if args.image and not Path(args.image).is_file():
        G.die(f"no such image: {args.image}")
    G.backends(args.backend)
    prompt = G.apply_brand(args.prompt, args.brand, args.scheme, args.style)

    print(f"◈ {args.count} clip(s) → {out.name}  "
          f"{G.DIM}({args.ar}, {args.resolution}, {args.duration}s"
          f"{', from ' + Path(args.image).name if args.image else ''})"
          f"{G.RESET}")

    for target in targets:
        job = Path(str(target) + ".job.json")
        data, model, backend = generate(args, prompt, job, target)
        target.write_bytes(data)
        if args.no_audio and model.startswith("gemini-omni"):
            strip_audio(target)
        G.provenance(target, prompt, model, backend)
        G.report(target, f"{backend}/{model}")
        if not model.startswith("gemini-omni"):
            job.unlink()
    return 0


if __name__ == "__main__":
    sys.exit(main())
