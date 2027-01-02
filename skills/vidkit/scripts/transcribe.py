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

"""Transcribe a recording locally with whisper.cpp, or via Gemini Transcribe 1.

`--engine whisper` (default) runs on-device — no audio leaves the machine.
`--engine gemini` uploads audio to `gemini-transcribe-1` (GA Dec 2026) for
up to 8 hours of audio, word-level timestamps, 8-speaker diarization
(`--diarize`), and up to 1,000 custom vocabulary terms (`--vocab`).

    python3 transcribe.py -i raw.mov -o out/talk
    python3 transcribe.py -i raw.mov -o out/talk --engine gemini --diarize \\
        --vocab "Cloud Run, GKE, Vertex AI, gcloud, Terraform, Pub/Sub"
"""

import argparse
import json
import re
import shutil
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

# vidlib first: importing it is what puts scripts/ on sys.path, so hostenv
# above it fails whenever this runs standalone rather than from a harness.
from vidlib import (CACHE, REPO_ROOT, clamp_cues, die, ffmpeg, hms, need,
                    parse_srt, probe, run, write_srt, write_vtt)
import hostenv  # noqa: E402

MODEL_REPO = "https://huggingface.co/ggerganov/whisper.cpp/resolve/main"
FILLER_PROMPT = "Um, so, uh, I was, like, hmm, going to, er, show this. Uh-huh."
GEMINI_TRANSCRIBE_MODEL = "gemini-transcribe-1"

MODELS = {
    "tiny.en": 78,
    "base.en": 148,
    "small.en": 488,
    "medium.en": 1530,
    "large-v3-turbo": 1620,
}


def fetch_model(name):
    """Download a GGML model into the cache once; reuse it forever after."""
    if name not in MODELS:
        die(f"unknown model '{name}'. Choose from: {', '.join(MODELS)}")

    models_dir = CACHE / "whisper"
    models_dir.mkdir(parents=True, exist_ok=True)
    target = models_dir / f"ggml-{name}.bin"
    if target.exists() and target.stat().st_size > 1_000_000:
        return target

    url = f"{MODEL_REPO}/ggml-{name}.bin"
    print(f"⬇  fetching whisper model {name} (~{MODELS[name]}MB) → {target}")
    partial = target.with_suffix(".bin.part")
    try:
        with urllib.request.urlopen(url, timeout=60) as response, \
                partial.open("wb") as handle:
            shutil.copyfileobj(response, handle)
    except (urllib.error.URLError, TimeoutError) as exc:
        partial.unlink(missing_ok=True)
        die(f"could not download {url}: {exc}")
    partial.rename(target)
    return target


def extract_audio(source, wav_path):
    """whisper.cpp only accepts 16 kHz mono PCM."""
    ffmpeg(["-i", str(source), "-vn", "-ac", "1", "-ar", "16000",
            "-c:a", "pcm_s16le", "-y", str(wav_path)])


INLINE_LIMIT = 18 * 1024 * 1024


def words_to_cues(words, max_len=42, max_gap=0.8):
    """Group word-level `(start, end, word, speaker)` items into caption cues.

    Speaker labels are stored on `cue["speaker"]` rather than prepended to
    `cue["text"]` so spoken-word count stays 1:1 with timed tokens for
    `captions.py --words` karaoke/highlight alignment. Each cue also retains
    its exact `words` span so `words_to_whisper_json()` serializes in one pass.
    """
    cues = []
    buf = []

    def flush():
        if not buf:
            return
        cue = {
            "start": buf[0]["start"],
            "end": buf[-1]["end"],
            "text": " ".join(x["word"] for x in buf),
            "words": list(buf),
        }
        if buf[0].get("speaker"):
            cue["speaker"] = buf[0]["speaker"]
        cues.append(cue)

    for item in words:
        w = str(item.get("word") or item.get("text") or "").strip()
        if not w:
            continue
        start = float(item.get("start", 0.0))
        end = float(item.get("end", start + 0.1))
        spk = item.get("speaker")
        if buf:
            cur_text = " ".join(x["word"] for x in buf)
            gap = start - buf[-1]["end"]
            spk_change = spk is not None and spk != buf[-1].get("speaker")
            if spk_change or gap > max_gap or (max_len and len(cur_text) + 1 + len(w) > max_len):
                flush()
                buf = []
        buf.append({"start": start, "end": end, "word": w, "speaker": spk})
    flush()
    return cues


def _clamp_cues_with_meta(raw_cues, duration_s, min_len=0.2):
    """Clamp cues to `[0, duration_s]` via vidlib while preserving `speaker` and `words`."""
    out = []
    for cue in raw_cues:
        clamped = clamp_cues([cue], duration_s, min_len=min_len)
        if not clamped:
            continue
        item = dict(clamped[0])
        if cue.get("speaker"):
            item["speaker"] = cue["speaker"]
        if cue.get("words") is not None:
            item["words"] = cue["words"]
        out.append(item)
    return out


def words_to_whisper_json(words, cues):
    """Emit a whisper.cpp `-ojf` compatible JSON payload in a single O(N) pass."""
    transcription = []
    cursor = 0
    total_words = len(words)
    for cue in cues:
        start, end, text = cue["start"], cue["end"], cue["text"]
        if cue.get("words") is not None:
            seg_words = cue["words"]
        else:
            # Single-pass monotonic partition when caller passes plain cues without spans.
            while cursor < total_words and float(words[cursor].get("end", 0.0)) <= start - 0.02:
                cursor += 1
            seg_words = []
            while cursor < total_words:
                w = words[cursor]
                w_start = float(w.get("start", 0.0))
                if w_start > end + 0.02:
                    break
                seg_words.append(w)
                cursor += 1
        tokens = [
            {
                "text": " " + str(w.get("word") or w.get("text") or "").strip(),
                "offsets": {
                    "from": int(round(float(w.get("start", start)) * 1000)),
                    "to": int(round(float(w.get("end", end)) * 1000)),
                },
                # autocut.py --fillers reads word timings from t_dtw (centiseconds,
                # the end of the word); Gemini's own word end serves the same role.
                "t_dtw": int(round(float(w.get("end", end)) * 100)),
            }
            for w in seg_words
        ]
        seg = {
            "offsets": {"from": int(round(start * 1000)), "to": int(round(end * 1000))},
            "text": text,
            "tokens": tokens,
        }
        if cue.get("speaker"):
            seg["speaker"] = cue["speaker"]
        transcription.append(seg)
    return {"engine": GEMINI_TRANSCRIBE_MODEL, "words": words, "transcription": transcription}


FILE_POLL_TIMEOUT = 300.0


def transcribe_gemini(wav_path, duration_s, args, out_prefix):
    """Transcribe via Gemini Transcribe 1 (`gemini-transcribe-1`) with word timings."""
    sys.path.insert(0, str(REPO_ROOT / "skills/artgen/scripts"))
    import genailib as G  # noqa: PLC0415
    _, types = G.load_genai()

    vocab_terms = [t.strip() for t in re.split(r"[,;\n]+", args.vocab or "") if t.strip()][:1000]
    lang = (args.language or "").strip()
    explicit_lang = lang if lang and lang.lower() != "auto" else None
    # Inline requests are capped near 20MB (about 10 minutes of 16kHz WAV), so
    # longer audio goes through the Files API on AI Studio and is deleted after.
    inline = wav_path.stat().st_size <= INLINE_LIMIT
    audio_bytes = wav_path.read_bytes() if inline else None
    uploads = {}

    def audio_part(client):
        if inline:
            return types.Part.from_bytes(data=audio_bytes, mime_type="audio/wav")
        if client.vertexai:
            # Raise a normal exception (not SystemExit) so G.attempt can fall
            # through to AI Studio's Files API under --backend auto.
            raise RuntimeError(
                f"{wav_path.name} is over the {INLINE_LIMIT // 2**20}MB inline limit and "
                "Vertex has no Files API; retry on AI Studio or use --engine whisper."
            )
        if id(client) not in uploads:
            uploaded = client.files.upload(file=str(wav_path))
            uploads[id(client)] = (client, uploaded)
        else:
            uploaded = uploads[id(client)][1]
        deadline = time.monotonic() + FILE_POLL_TIMEOUT
        while uploaded.state and uploaded.state.name == "PROCESSING":
            if time.monotonic() >= deadline:
                raise RuntimeError(
                    f"Files API timed out after {int(FILE_POLL_TIMEOUT)}s processing {wav_path.name}"
                )
            time.sleep(3)
            uploaded = client.files.get(name=uploaded.name)
            uploads[id(client)] = (client, uploaded)
        if uploaded.state and uploaded.state.name != "ACTIVE":
            raise RuntimeError(
                f"Files API upload {uploaded.name} is in state {uploaded.state.name}"
            )
        return uploaded

    prompt = (
        "Transcribe this audio accurately with word-level timestamps in seconds. "
        + (f"Spoken language: {explicit_lang}. " if explicit_lang else "")
        + ("Include speaker labels (Speaker 1, Speaker 2, ...) for speaker changes. "
           if args.diarize else "")
        + ("Preserve filler words (um, uh, erm, er, ah, hmm) verbatim. "
           if args.fillers else "")
        + (f"Custom vocabulary: {', '.join(vocab_terms)}. " if vocab_terms else "")
        + 'Return strict JSON: {"words": [{"word": "...", "start": 0.12, "end": 0.45'
        + (', "speaker": "Speaker 1"' if args.diarize else "")
        + "}]}."
    )

    schema = {
        "type": "object",
        "properties": {
            "words": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "word": {"type": "string"},
                        "start": {"type": "number"},
                        "end": {"type": "number"},
                        "speaker": {"type": "string"},
                    },
                    "required": ["word", "start", "end"],
                },
            }
        },
        "required": ["words"],
    }

    def call(client, model):
        part = audio_part(client)
        cfg_kwargs = {
            "response_mime_type": "application/json",
            "response_schema": schema,
        }
        atc = getattr(types, "AudioTranscriptionConfig", None)
        if atc is not None and model == GEMINI_TRANSCRIBE_MODEL:
            try:
                cfg_kwargs["audio_transcription_config"] = atc(
                    word_level_timestamps=True,
                    speaker_diarization=bool(args.diarize),
                    **({"language_code": explicit_lang} if explicit_lang else {}),
                    **({"custom_vocabulary": vocab_terms} if vocab_terms else {}),
                )
            except TypeError:
                pass
        resp = client.models.generate_content(
            model=model,
            contents=[part, prompt],
            config=types.GenerateContentConfig(**cfg_kwargs),
        )
        text = (resp.text or "").strip()
        if not text:
            return None
        return json.loads(text)

    chain = [GEMINI_TRANSCRIBE_MODEL, "gemini-helium", "gemini-3.8-flash"]
    try:
        data, used, backend = G.attempt(chain, call, prefer=args.backend)
    finally:
        for client, uploaded in uploads.values():
            try:
                client.files.delete(name=uploaded.name)
            except Exception:  # noqa: BLE001 - best effort; files expire anyway
                pass
    words = data.get("words") or []
    if not words:
        die(f"{used} returned no transcript words.")
    raw_cues = words_to_cues(words, max_len=args.max_len or 42)
    cues = _clamp_cues_with_meta(raw_cues, duration_s)
    # Always write the JSON (including raw words for autocut --fillers) even if
    # short isolated utterances fell under the 200ms subtitle cue cutoff.
    out_prefix.with_suffix(".json").write_text(
        json.dumps(words_to_whisper_json(words, cues), indent=2) + "\n",
        encoding="utf-8")
    srt = out_prefix.with_suffix(".srt")
    write_srt(srt, cues)
    write_vtt(out_prefix.with_suffix(".vtt"), cues)
    txt_lines = [
        (f"[{cue['speaker']}] {cue['text']}" if cue.get("speaker") else cue["text"])
        for cue in cues
    ]
    out_prefix.with_suffix(".txt").write_text(
        ("\n".join(txt_lines) + "\n") if txt_lines else "", encoding="utf-8")
    print(f"  transcribed via {backend}/{used}")
    return cues


def main():
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--input", "-i", required=True, help="video or audio file")
    ap.add_argument("--output", "-o", required=True,
                    help="output prefix, without extension")
    ap.add_argument("--engine", default="whisper", choices=["whisper", "gemini"],
                    help="whisper (local/private default) or gemini (gemini-transcribe-1)")
    ap.add_argument("--model", default="small.en", choices=sorted(MODELS))
    ap.add_argument("--language", "-l", default="en",
                    help="spoken language, or 'auto'")
    ap.add_argument("--vocab", default="",
                    help="comma-separated jargon to prime the decoder with")
    ap.add_argument("--max-len", type=int, default=42,
                    help="max characters per caption line (0 = whisper default)")
    ap.add_argument("--threads", type=int, default=8)
    ap.add_argument("--fillers", action="store_true",
                    help="keep um/uh in the transcript, for autocut.py --fillers")
    ap.add_argument("--vad", action="store_true",
                    help="voice-activity gate; drops hallucinated text in silence")
    ap.add_argument("--diarize", action="store_true",
                    help="with --engine gemini: label up to 8 speakers")
    ap.add_argument("--backend", default="auto", choices=["auto", "vertex", "aistudio"],
                    help="with --engine gemini: API backend preference")
    args = ap.parse_args()

    source = Path(args.input)
    if not source.exists():
        die(f"input not found: {source}")

    meta = probe(source)
    if not meta["has_audio"]:
        die(f"{source} has no audio track — nothing to transcribe.")

    out_prefix = Path(args.output)
    out_prefix.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="vidkit-asr-") as tmp:
        wav = Path(tmp) / "audio.wav"
        print(f"🎧 extracting audio  ({hms(meta['duration'])})")
        extract_audio(source, wav)

        if args.engine == "gemini":
            print(f"📝 transcribing with {GEMINI_TRANSCRIBE_MODEL} …")
            cues = transcribe_gemini(wav, meta["duration"], args, out_prefix)
        else:
            whisper = need("whisper-cli", hostenv.whisper_hint())
            model = fetch_model(args.model)
            cmd = [whisper, "-m", str(model), "-f", str(wav),
                   "-of", str(out_prefix), "-l", args.language,
                   "-t", str(args.threads),
                   "-osrt", "-ovtt", "-otxt", "-ojf",
                   "-sow", "-np"]
            if args.max_len:
                cmd += ["-ml", str(args.max_len)]
            if args.fillers:
                cmd += ["-nfa", "--dtw", args.model.replace("-v3-turbo", ".v3.turbo")]
            prompt = " ".join(p for p in (FILLER_PROMPT if args.fillers else "",
                                          args.vocab) if p)
            if prompt:
                cmd += ["--prompt", prompt]
            if args.vad:
                cmd += ["--vad"]

            print(f"📝 transcribing with {args.model} …")
            run(cmd, capture=True)

            srt = out_prefix.with_suffix(".srt")
            if not srt.exists():
                die("whisper produced no .srt — check the audio track.")
            cues = clamp_cues(parse_srt(srt), meta["duration"])
            if not cues:
                die("every cue was empty or out of range — try a larger --model.")
            write_srt(srt, cues)
            write_vtt(out_prefix.with_suffix(".vtt"), cues)

    srt = out_prefix.with_suffix(".srt")
    words = len(out_prefix.with_suffix(".txt").read_text().split()) \
        if out_prefix.with_suffix(".txt").exists() else 0

    print(f"✓ {srt}  ({len(cues)} cues, {words} words)")
    for suffix in (".vtt", ".txt", ".json"):
        if out_prefix.with_suffix(suffix).exists():
            print(f"  {out_prefix.with_suffix(suffix)}")
    fillers = f" --fillers {out_prefix}.json" if args.fillers else ""
    print(f"  Next: cut the dead air →  python3 autocut.py -i {source} "
          f"-o {out_prefix.parent}/cut.json{fillers}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
