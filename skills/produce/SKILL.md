---
name: produce
description: End-to-end procedural video & content studio — turn raw images, video shorts, scripts, and code into polished 9:16 reels and 16:9 marketing or educational videos using HyperFrames, Nano Banana 3, Lyria 4, headless Blender Cycles, procedural SFX, and an interactive Editorial Review Studio. Trigger via /produce.
disable-model-invocation: true
---

# Produce: Antigravity Procedural Video & Content Studio

One flagship workflow that turns raw images, phone/screen clips, scripts, and ideas into
broadcast-ready **9:16 reels** and **16:9 long-form marketing or educational videos** —
autonomously selecting the best procedural or generative tool per shot, pausing at the exact
human hooks you choose, and handing you an interactive **Editorial Review Studio** to mark up
frames, waveforms, and captions before final mastering.

---

## 🎯 Goal

Start from a brief plus whatever assets you already have (screenshots, product photos, video
shorts, diagrams, or nothing at all) and finish with a mastered `-14 LUFS` MP4 (in `9:16`,
`16:9`, or both) plus an editable HyperFrames HTML project and optional Kdenlive `.mlt` handoff.

Every production begins with a lightweight **Production Charter (`charter.json`)** so you decide
up front which tracks AI runs autonomously (motion graphics, whooshes/SFX, music, 3D hero shots)
and where you want a hook (editing the script, recording your own voiceover on your mic, or
marking up the rough cut in the Editorial Review Studio).

---

## 📋 Step-by-Step Workflow

1. **Production Charter — align autonomy vs. human hooks first.** Before generating media, ask
   the user (or confirm defaults) and write `out/<project>/charter.json`:

   | Track | Options | Recommended Default |
   | --- | --- | --- |
   | **Format** | `9:16` Reel · `16:9` Long-Form · `1:1` Social · `both` (`16:9` + `9:16`) | Ask once |
   | **Script** | `review` (AI drafts `script.md`, pause for user tweaks) · `auto` · `human` | `review` |
   | **Voiceover** | `ai` (Gemini 3.8 TTS / voice clone) · `human` (user mic via `/sound record.py` or REAPER) · `hybrid` (`voice.py --human`) · `none` | Ask once |
   | **Visuals & Motion** | `auto` (HyperFrames + Nano Banana 3 + headless Blender `scene.py` + user clips) · `review` (pause after contact sheet) | `auto` |
   | **Music & Procedural SFX** | `auto` (Lyria 4 + `sound/foley.py` whooshes/impacts/beats) · `review` | `auto` |
   | **Final Review** | `studio` (open Editorial Review Studio for spatial + waveform markup) · `auto` | `studio` |

2. **Script & Storyboard (`script.md` + `storyboard.json`).** Draft a beat-by-beat script timed
   to the target duration (roughly 140–160 words/minute for reels, 130–145 wpm for explainers).
   Pause for user edits whenever `charter.script == "review"`.

3. **Voiceover & Word Timing.** Execute the chosen voice hook:
   ```bash
   # AI voice (Gemini 3.8 TTS) or user's consented voice clone:
   python3 ../artgen/scripts/voice.py -i out/reel/script.md -o out/reel/voice.wav --voice Charon --style "crisp, energetic"

   # OR user's own mic recording (or REAPER/OBS studio.py):
   python3 ../sound/scripts/record.py --clean -o out/reel/voice.wav

   # Generate exact word-level timestamps for animated captions & scene cuts:
   python3 ../vidkit/scripts/transcribe.py -i out/reel/voice.wav -o out/reel/voice --engine gemini
   ```

4. **Visual Assets & Procedural 3D — prepare shots before composing:**
   * **2.5D Parallax Layers & Transparent Assets (Nano Banana 3):**
     ```bash
     python3 ../artgen/scripts/image.py -p "split into foreground, midground, backdrop" \
       -r raw/photo.png --decompose -o out/reel/assets/parallax.png
     python3 ../artgen/scripts/image.py -p "glass 3D metric badge" --transparent \
       -o out/reel/assets/badge.png --brand google
     ```
   * **Photorealistic Procedural 3D Hero Shots (Zambrini pattern, no MCP):**
     ```bash
     python3 ../render3d/scripts/scene.py scaffold -o out/reel/scene3d --width 1080 --height 1920 --frames 90
     python3 ../render3d/scripts/scene.py preview -s out/reel/scene3d --frames 1,30,60,90 --contact-sheet out/reel/scene3d-qa.png
     python3 ../render3d/scripts/scene.py render -s out/reel/scene3d -o out/reel/assets/hero3d.mp4 --samples 128 --gpu
     ```
   * **AI Video B-Roll Gaps:** `../artgen/scripts/video.py` (`gemini-omni-1.2-flash` up to 15s / 4K or `--veo` for Veo 3.1 exact frame lock).

5. **Music, Beat-Sync, Procedural SFX & Audio Master:**
   ```bash
   # Full-length 48kHz stereo track in one call (Lyria 4):
   python3 ../artgen/scripts/music.py -p "modern electronic launch beat, crisp percussion, 118 bpm" \
     --duration 45 -o out/reel/music.wav

   # Detect beat timestamps so transitions & SFX lock onto downbeats:
   python3 ../sound/scripts/foley.py beats -i out/reel/music.wav -o out/reel/beats.json

   # Synthesize transition whooshes, risers, impacts & UI clicks from a JSON cue sheet:
   python3 ../sound/scripts/foley.py cues -i out/reel/cues.json -o out/reel/sfx.wav --duration 45

   # Master voice + ducked music + SFX into one -14 LUFS track before composing:
   python3 ../sound/scripts/mix.py -v out/reel/voice.wav -m out/reel/music.wav \
     -s out/reel/sfx.wav@0 -o out/reel/master-audio.wav --duck 14
   ```

6. **Compose in HyperFrames + Render Draft & Visual QA Contact Sheet:**
   Scaffold the Apache-2.0 **HyperFrames** composition (preserving any reviewed `storyboard.json`
   and using `master-audio.wav` as the sole mastered audio track), then check and render:
   ```bash
   python3 scripts/hf_bridge.py init -o out/reel --format 9:16 \
     --title "Ship in 90 Seconds" --media raw/demo.mp4 --media raw/hero.png \
     --audio out/reel/master-audio.wav
   python3 scripts/hf_bridge.py render -p out/reel -o out/reel/draft.mp4 \
     --contact-sheet out/reel/qa-sheet.png
   ```
   Inspect `out/reel/qa-sheet.png` first — fix any clipped text, low contrast, or awkward crops
   before inviting the user to review.

7. **Editorial Review Studio & Iterative Refinement Loop:**
   ```bash
   python3 ../../scripts/review_studio.py --project out/reel --port 8765 --open
   ```
   The user scrubs the draft video, draws bounding boxes/pins on frames or artwork, drags audio
   waveform ranges (e.g. "lower music here", "add whoosh", "I'll re-record this line"), edits
   captions inline, and clicks **Save Feedback**. Then ingest and apply every note:
   ```bash
   python3 scripts/feedback.py -i out/reel/review_feedback.json \
     --extract-frames out/reel/qa-crops --apply-script-edits
   ```
   Re-render only the changed range (`hf_bridge.py render --start ... --end ...`) or full pass,
   and finish with `../vidkit/scripts/publish.py` for `-14 LUFS` broadcast loudness, captions,
   chapters, and poster frame.

---

## 💡 Concrete Example

Turning 2 phone clips + 3 product screenshots into a 45-second `9:16` launch reel with human
script review, AI voiceover, Lyria 4 soundtrack, procedural SFX, and Editorial Review Studio:

```bash
mkdir -p out/launch-reel

# 1. Generate voiceover after user approves out/launch-reel/script.md
python3 ../artgen/scripts/voice.py -i out/launch-reel/script.md \
  -o out/launch-reel/voice.wav --voice Charon --style "confident, crisp"

# 2. Generate 45s soundtrack (Lyria 4) + beat grid + transition whooshes, then master audio
python3 ../artgen/scripts/music.py -p "upbeat minimal tech pulse, warm synths, 120 bpm" \
  --duration 45 -o out/launch-reel/music.wav
python3 ../sound/scripts/foley.py beats -i out/launch-reel/music.wav -o out/launch-reel/beats.json
python3 ../sound/scripts/foley.py sfx whoosh -o out/launch-reel/whoosh.wav --duration 0.55
python3 ../sound/scripts/mix.py -v out/launch-reel/voice.wav -m out/launch-reel/music.wav \
  -s out/launch-reel/whoosh.wav@3.5 -o out/launch-reel/master-audio.wav --duck 14

# 3. Scaffold HyperFrames 9:16 project with brand tokens, local media & mastered audio
python3 scripts/hf_bridge.py init -o out/launch-reel --format 9:16 \
  --title "Meet Creative Stack v2" --subtitle "100% code-driven reels & films" \
  --cta "Try it in Antigravity" --url "github.com/ksprashu/creative-stack" \
  --media raw/clip1.mp4 --media raw/shot1.png --media raw/clip2.mp4 \
  --audio out/launch-reel/master-audio.wav

# 4. Check, render draft + QA sheet, then open Editorial Review Studio
python3 scripts/hf_bridge.py render -p out/launch-reel -o out/launch-reel/draft.mp4 \
  --contact-sheet out/launch-reel/qa-sheet.png
python3 ../../scripts/review_studio.py --project out/launch-reel --port 8765 --open

# 5. After user saves feedback, inspect crops & apply edits, re-render final cut, then publish
python3 scripts/feedback.py -i out/launch-reel/review_feedback.json \
  --extract-frames out/launch-reel/qa-crops --apply-script-edits
# Update index.html / media / audio per the feedback checklist, then render a fresh cut:
python3 scripts/hf_bridge.py render -p out/launch-reel -o out/launch-reel/final.mp4 \
  --contact-sheet out/launch-reel/final-qa.png
python3 ../vidkit/scripts/publish.py -i out/launch-reel/final.mp4 -o out/launch-reel/publish
```

---

## 🚫 Hard Constraints

*   **NEVER** start generating paid API media (Lyria 4, Omni 1.2, Veo 3.1, TTS) before confirming
    the Production Charter (`charter.json`) and voiceover preference. Users often want to tweak
    the script or record their own microphone take first, and generating unapproved audio or
    video wastes quota and forces rework.
*   **NEVER** ship a HyperFrames or Blender render without inspecting its contact sheet PNG
    first. Overflowing headlines, clipped 9:16 safe-zone captions, or dark Cycles exposures are
    invisible in exit codes and take seconds to catch visually.
*   **NEVER** sign into or bill a HeyGen cloud account when running HyperFrames. Creative Stack
    uses HyperFrames strictly as a local Apache-2.0 HTML-to-MP4 engine (`DO_NOT_TRACK=1`,
    `HYPERFRAMES_TELEMETRY=0`) paired with Google Gemini / Vertex AI and local tools.
*   **NEVER** leave a screen recording or terminal clip unredacted before dropping it into a
    reel or explainer. Run `../vidkit/scripts/vidscan.py --check` on screen captures and
    `../shot/scripts/scan.py --check` on screenshots first so tokens never leak into published
    video.
*   **NEVER** skip final EBU R128 loudness mastering (`-14 LUFS`, `-1.0 dBTP`). Mixing voiceover,
    Lyria music, and procedural SFX without two-pass loudness normalisation produces jarring
    volume jumps on social feeds and YouTube.
*   **NEVER** apply `review_feedback.json` blindly without extracting and viewing annotated frame
    crops (`feedback.py --extract-frames`) when spatial `box_2d` annotations are present. A
    bounding box carries layout intent that prose alone often underspecifies.
