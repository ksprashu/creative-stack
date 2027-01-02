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

"""Generate or transform brand-consistent images with Nano Banana 3 / Gemini Image.

    python3 image.py -p "isometric diagram of a build pipeline" -o out/hero.png
    python3 image.py -p "the same robot, now waving" -r out/hero.png -o out/wave.png
    python3 image.py -p "glass badge icon" -o out/badge.png --transparent
    python3 image.py -p "split into foreground, midground, sky" -r photo.png --decompose -o out/layers.png
    python3 image.py -p "clean SaaS architecture diagram" --svg -o out/arch.svg
    python3 image.py -p "upscale cleanly" -r draft.png --upscale --size 4K -o out/hero-4k.png

Nano Banana 3 (`gemini-nano-banana-3`) unlocks native alpha transparency,
3-6 layer raster decomposition (for 2.5D parallax reels), editable layered SVG
output, and direct 2K/4K/8K upsampling while falling back gracefully to Nano
Banana 2.1 / 2 / Pro for standard generation.
"""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import genailib as G  # noqa: E402

# Best first: Nano Banana 3 (GA Dec 2026), then 2.1, then 2, then Pro.
MODEL_SEQUENCE = [
    "gemini-nano-banana-3",
    "gemini-nano-banana-2.1",
    "gemini-3.1-flash-image",
    "gemini-3.1-flash-lite-image",
    "gemini-3-pro-image",
]
NANO_BANANA_3_ONLY = ["gemini-nano-banana-3"]
DEFAULT_VERIFIER = "gemini-helium"
VERIFIER_SEQUENCE = ["gemini-helium", "gemini-4-hydrogen", "gemini-3.8-flash"]

ASPECTS = ["1:1", "16:9", "9:16", "4:3", "3:4", "3:2", "2:3", "21:9", "5:4", "4:5"]
SIZES = ["1K", "2K", "4K", "8K"]


def load_pil():
    try:
        from PIL import Image
    except ImportError:
        G.die("Pillow is not installed. Run:\n"
              f"  uv pip install --python {G.REPO_ROOT}/.venv/bin/python Pillow")
    return Image


def chain(primary, has_references, nb3_only=False):
    """The model order for this call.

    flash-lite is removed whenever reference images are attached: it is not
    tuned for multi-reference grounding and will cheerfully ignore the
    references rather than fail, which is the worst of both outcomes.
    Tasks exclusive to Nano Banana 3 (`--transparent`, `--decompose`, `--svg`,
    `--upscale`, `8K`) pin `gemini-nano-banana-3` and reject older models.
    """
    if nb3_only:
        if primary and primary not in NANO_BANANA_3_ONLY:
            G.die(f"--transparent/--decompose/--svg/--upscale/8K require "
                  f"{NANO_BANANA_3_ONLY[0]}, got --model {primary}")
        return list(NANO_BANANA_3_ONLY)
    models = G.chain_for(primary, MODEL_SEQUENCE)
    if has_references:
        models = [m for m in models if "flash-lite" not in m]
    return models


def _all_parts(response):
    parts = list(getattr(response, "parts", None) or [])
    for candidate in getattr(response, "candidates", None) or []:
        content = getattr(candidate, "content", None)
        if content and content.parts:
            parts += list(content.parts)
    return parts


def _image_bytes(response):
    """The first inline raster image in a generate_content response, or None."""
    for part in _all_parts(response):
        blob = getattr(part, "inline_data", None)
        if blob and blob.data and (getattr(blob, "mime_type", "") or "").startswith("image/"):
            if blob.mime_type != "image/svg+xml":
                return blob.data
    for part in _all_parts(response):
        blob = getattr(part, "inline_data", None)
        if blob and blob.data:
            return blob.data
    return None


def _all_media_outputs(response):
    """Return list of `(mime_type, bytes)` for multi-layer or SVG+PNG responses."""
    outputs = []
    seen = set()
    for part in _all_parts(response):
        blob = getattr(part, "inline_data", None)
        if blob and blob.data:
            key = (getattr(blob, "mime_type", "image/png"), len(blob.data), blob.data[:24])
            if key not in seen:
                seen.add(key)
                outputs.append((getattr(blob, "mime_type", "image/png") or "image/png", blob.data))
        text = getattr(part, "text", None)
        if text and "<svg" in text and "</svg>" in text:
            start = text.index("<svg")
            end = text.rindex("</svg>") + len("</svg>")
            svg_bytes = text[start:end].encode("utf-8")
            key = ("image/svg+xml", len(svg_bytes), svg_bytes[:24])
            if key not in seen:
                seen.add(key)
                outputs.append(("image/svg+xml", svg_bytes))
    return outputs


def validate_mode_outputs(outputs, svg=False, decompose=False):
    """Ensure model outputs satisfy the requested specialized mode."""
    if svg:
        if not any(m == "image/svg+xml" for m, _ in outputs):
            return None
        return outputs
    if decompose:
        rasters = [(m, b) for m, b in outputs if m != "image/svg+xml"]
        if len(rasters) < 2:
            return None
        return rasters
    return outputs or None


def build_image_config_kwargs(aspect, size, transparent=False, task=None):
    """Build ImageConfig kwargs cleanly (pure function, unit-tested)."""
    kwargs = {"aspect_ratio": aspect, "image_size": size}
    if transparent:
        kwargs["background"] = "transparent"
    if task:
        kwargs["task"] = task
    return kwargs


def _make_image_config(types, kwargs):
    """Instantiate types.ImageConfig, falling back cleanly on older SDK fields."""
    try:
        return types.ImageConfig(**kwargs)
    except TypeError:
        safe = {k: v for k, v in kwargs.items() if k in ("aspect_ratio", "image_size")}
        return types.ImageConfig(**safe)


def generate(prompt, references, aspect, size, prefer, primary, seed,
             transparent=False, decompose=False, svg=False, upscale=False):
    """Generate image/layers/SVG. Returns `(outputs, model, backend)`."""
    _, types = G.load_genai()
    Image = load_pil()

    refs = []
    for path in references:
        try:
            refs.append(Image.open(path))
        except OSError as exc:
            G.warn(f"skipping reference {path}: {exc}")

    task = None
    if svg:
        task = "SVG_LAYERING"
    elif upscale:
        task = "UPSCALE"
    elif decompose:
        task = "LAYER_DECOMPOSITION"

    nb3_only = bool(transparent or decompose or svg or upscale or size == "8K")
    model_chain = chain(primary, bool(refs), nb3_only=nb3_only)
    img_kwargs = build_image_config_kwargs(aspect, size, transparent=transparent, task=task)

    def call(client, model):
        config = types.GenerateContentConfig(
            image_config=_make_image_config(types, img_kwargs),
            **({"seed": seed} if seed is not None else {}))
        response = client.models.generate_content(
            model=model, contents=[prompt, *refs], config=config)
        if decompose or svg:
            outputs = _all_media_outputs(response)
            validated = validate_mode_outputs(outputs, svg=svg, decompose=decompose)
            if not validated:
                expected = "an SVG payload" if svg else "at least 2 raster layers"
                G.warn(f"{model} did not return {expected}")
                return None
            return validated
        data = _image_bytes(response)
        return [("image/png", data)] if data else None

    return G.attempt(model_chain, call, prefer=prefer)


def verify(prompt, data, model, prefer):
    """(passed, reason) from a vision model looking at what we just made."""
    _, types = G.load_genai()
    question = (
        f'Analyse this image against the request: "{prompt}"\n\n'
        "1. Subject: does it show what was asked for?\n"
        "2. Text: if the request quoted specific words, are they present, "
        "correctly spelled and legible?\n"
        "3. Quality: any warped hands, duplicated limbs, garbled glyphs or "
        "obvious artefacts?\n\n"
        "Answer with exactly 'YES' or 'NO: <one sentence>'.")

    def call(client, name):
        response = client.models.generate_content(
            model=name,
            contents=[question,
                      types.Part.from_bytes(data=data, mime_type="image/png")])
        return (response.text or "").strip() or None

    verdict, _, _ = G.attempt(G.chain_for(model, VERIFIER_SEQUENCE), call,
                              prefer=prefer, quiet=True)
    return verdict.startswith("YES"), verdict


def refine(prompt, reason, model, prefer):
    """Rewrite the prompt to answer the verifier's objection."""
    def call(client, name):
        response = client.models.generate_content(
            model=name,
            contents=("You are a prompt engineer for a text-to-image model.\n"
                      f'Prompt: "{prompt}"\n'
                      f'It failed review: "{reason}"\n\n'
                      "Rewrite it to fix that specifically. Keep the subject "
                      "and style; be more explicit about layout and about any "
                      "text that must appear. Reply with the new prompt only, "
                      "no quotes and no commentary."))
        return (response.text or "").strip() or None

    try:
        better, _, _ = G.attempt(G.chain_for(model, VERIFIER_SEQUENCE), call,
                                 prefer=prefer, quiet=True)
    except SystemExit:
        return prompt
    return better


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--prompt", "-p", required=True)
    ap.add_argument("--output", "-o", required=True,
                    help="PNG (or .svg with --svg) to write; numbered when --count > 1")
    ap.add_argument("--reference", "-r", action="append", default=[],
                    help="an image to stay consistent with; repeatable")
    ap.add_argument("--ar", default="16:9", choices=ASPECTS)
    ap.add_argument("--size", default="2K", choices=SIZES)
    ap.add_argument("--transparent", action="store_true",
                    help="native RGBA transparency (Nano Banana 3)")
    task_group = ap.add_mutually_exclusive_group()
    task_group.add_argument("--decompose", action="store_true",
                            help="split image into 3-6 full-canvas RGBA layers for parallax (Nano Banana 3)")
    task_group.add_argument("--svg", action="store_true",
                            help="generate self-contained editable layered SVG + PNG preview (Nano Banana 3)")
    task_group.add_argument("--upscale", action="store_true",
                            help="upsample reference image to --size (2K/4K/8K, Nano Banana 3)")
    ap.add_argument("--count", "-n", type=int, default=1,
                    help="how many variations to generate")
    ap.add_argument("--seed", type=int,
                    help="fixed seed, for a reproducible variation")
    ap.add_argument("--model", default=MODEL_SEQUENCE[0],
                    help=f"primary model (default {MODEL_SEQUENCE[0]})")
    ap.add_argument("--verifier-model", default=DEFAULT_VERIFIER)
    ap.add_argument("--no-verify", action="store_true",
                    help="skip the review pass (one call instead of two)")
    ap.add_argument("--max-attempts", type=int, default=3,
                    help="generate/verify/refine rounds before giving up")
    ap.add_argument("--backend", default="auto",
                    choices=["auto", "vertex", "aistudio"])
    ap.add_argument("--brand", help="brand profile, e.g. google")
    ap.add_argument("--scheme", default="light", choices=["light", "dark"])
    ap.add_argument("--style", help="extra style note folded into the prompt")
    args = ap.parse_args()

    for path in args.reference:
        if not Path(path).is_file():
            G.die(f"no such reference image: {path}")
    if (args.decompose or args.upscale) and not args.reference:
        G.die("--decompose and --upscale require at least one --reference image")
    nb3_only = bool(args.transparent or args.decompose or args.svg
                    or args.upscale or args.size == "8K")
    chain(args.model, bool(args.reference), nb3_only=nb3_only)
    G.backends(args.backend)

    primary = args.model
    base = G.apply_brand(args.prompt, args.brand, args.scheme, args.style)
    out = G.prepare(args.output)
    skip_verify = args.no_verify or args.decompose or args.upscale or args.svg
    attempts = 1 if skip_verify else max(1, args.max_attempts)

    mode_bits = [args.ar, args.size]
    if args.transparent:
        mode_bits.append("alpha")
    if args.decompose:
        mode_bits.append("decompose")
    if args.svg:
        mode_bits.append("svg")
    if args.upscale:
        mode_bits.append("upscale")
    if args.brand:
        mode_bits.append(f"brand {args.brand}")
    print(f"◈ {args.count} asset(s) → {out.name}  {G.DIM}({', '.join(mode_bits)}){G.RESET}")

    written = []
    for index in range(args.count):
        target = (out if args.count == 1
                  else out.with_name(f"{out.stem}-{index + 1}{out.suffix}"))
        prompt = base
        outputs, model, backend = [], primary, args.backend
        for attempt in range(1, attempts + 1):
            outputs, model, backend = generate(
                prompt, args.reference, args.ar, args.size, args.backend,
                primary, args.seed, transparent=args.transparent,
                decompose=args.decompose, svg=args.svg, upscale=args.upscale)
            if skip_verify:
                break
            raster = next((b for m, b in outputs if m != "image/svg+xml"), outputs[0][1])
            passed, reason = verify(args.prompt, raster, args.verifier_model,
                                    args.backend)
            if passed:
                break
            print(f"  {G.YELLOW}!{G.RESET} attempt {attempt}/{attempts}: {reason}")
            if attempt < attempts:
                prompt = refine(prompt, reason, args.verifier_model, args.backend)
                print(f"    {G.DIM}refined: {prompt[:110]}…{G.RESET}")
            else:
                print(f"  {G.YELLOW}!{G.RESET} keeping the last attempt unverified")

        if args.svg:
            svg_blob = next((b for m, b in outputs if m == "image/svg+xml"), None)
            png_blob = next((b for m, b in outputs if m != "image/svg+xml"), None)
            if svg_blob:
                svg_out = target.with_suffix(".svg")
                svg_out.write_bytes(svg_blob)
                G.provenance(svg_out, prompt, model, backend)
                G.report(svg_out, f"{backend}/{model}")
                written.append(svg_out)
            if png_blob:
                preview_out = target.with_suffix(".png")
                preview_out.write_bytes(png_blob)
                G.report(preview_out, "preview")
                written.append(preview_out)
        elif args.decompose and len(outputs) > 1:
            for layer_idx, (_, blob) in enumerate(outputs, 1):
                layer_path = target.with_name(f"{target.stem}-layer-{layer_idx:02d}.png")
                layer_path.write_bytes(blob)
                G.provenance(layer_path, prompt, model, backend)
                G.report(layer_path, f"layer {layer_idx}/{len(outputs)}")
                written.append(layer_path)
        else:
            target.write_bytes(outputs[0][1])
            G.provenance(target, prompt, model, backend)
            G.report(target, f"{backend}/{model}")
            written.append(target)

    return 0 if written else 1


if __name__ == "__main__":
    sys.exit(main())
