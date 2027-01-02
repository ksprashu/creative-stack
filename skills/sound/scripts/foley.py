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

"""Mathematically synthesize transition SFX, foley, and ambient beds from code.

Zero samples, zero licenses, deterministic seeds — inspired by 100%-code
procedural video pipelines. Generates 48 kHz stereo 24-bit WAVs for:

  - Transition & motion SFX: `whoosh`, `riser`, `sub-drop`, `impact`, `click`,
    `chime`, `tick` (typewriter/UI), `pop`
  - Ambient / natural foley: `wind`, `rain`, `room-tone`

Also provides lightweight `beats` detection (SciPy spectral-flux onset picker,
no heavy librosa/numba install) so `/produce` can snap reel scene cuts and SFX
whooshes directly onto downbeats in your music track.

    python3 foley.py sfx whoosh -o out/whoosh.wav --duration 0.65
    python3 foley.py sfx sub-drop -o out/drop.wav --duration 1.2
    python3 foley.py sfx wind -o out/forest-wind.wav --duration 12 --seed 42
    python3 foley.py cues -i out/cues.json -o out/sfx-track.wav --duration 45
    python3 foley.py beats -i out/music.wav -o out/beats.json
"""

import argparse
import json
import math
import sys
import wave
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import soundlib as S  # noqa: E402

RATE = S.RATE  # 48000 Hz


def _load_dsp():
    try:
        import numpy as np
        from scipy import signal
    except ImportError as exc:
        S.die(f"numpy and scipy are required for foley.py ({exc}). Run:\n"
              f"  uv pip install --python {S.REPO_ROOT}/.venv/bin/python numpy scipy")
    return np, signal


def write_wav_stereo(path, stereo, rate=RATE):
    """Write float32/float64 stereo array `[-1, 1]` as 24-bit PCM WAV."""
    import numpy as np
    arr = np.asarray(stereo, dtype=np.float64)
    if arr.ndim == 1:
        arr = np.stack([arr, arr], axis=1)
    peak = float(np.max(np.abs(arr))) if arr.size else 0.0
    if peak > 0.98:
        arr = arr * (0.95 / peak)
    clipped = np.clip(arr, -1.0, 1.0)
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        import soundfile as sf  # noqa: PLC0415
        sf.write(str(out), clipped, int(rate), subtype="PCM_24", format="WAV")
    except ImportError:
        # Vectorized little-endian 24-bit PCM fallback (no per-sample Python loop)
        ints = np.round(clipped * 8388607.0).astype("<i4").reshape(-1)
        raw = ints.view(np.uint8).reshape(-1, 4)[:, :3].tobytes()
        with wave.open(str(out), "wb") as wf:
            wf.setnchannels(2)
            wf.setsampwidth(3)
            wf.setframerate(int(rate))
            wf.writeframes(raw)
    return out


def _butter_band(signal, data, lo_hz, hi_hz, rate=RATE, order=3):
    nyq = rate * 0.5
    lo = max(20.0, min(lo_hz, nyq - 100.0)) / nyq
    hi = max(lo * nyq + 20.0, min(hi_hz, nyq - 50.0)) / nyq
    sos = signal.butter(order, [lo, hi], btype="bandpass", output="sos")
    return signal.sosfilt(sos, data)


def synth_whoosh(duration=0.65, seed=7, rate=RATE):
    """Swept resonant filtered noise with stereo pan movement."""
    np, signal = _load_dsp()
    rng = np.random.default_rng(seed)
    n = max(64, int(round(duration * rate)))
    t = np.linspace(0.0, duration, n, endpoint=False)
    p = t / max(duration, 1e-6)
    noise = rng.normal(0.0, 1.0, n)

    # Multi-band time-varying blend simulating a sweeping bandpass from 220Hz -> 3.4kHz -> 400Hz
    low = _butter_band(signal, noise, 180, 650, rate)
    mid = _butter_band(signal, noise, 600, 1900, rate)
    high = _butter_band(signal, noise, 1800, 5200, rate)
    sweep_curve = np.sin(np.pi * p) ** 1.6
    w_high = sweep_curve ** 2
    w_mid = np.sin(np.pi * p)
    w_low = 1.0 - 0.65 * sweep_curve
    mono = (0.55 * w_low * low + 0.85 * w_mid * mid + 0.9 * w_high * high)
    env = np.sin(np.pi * p) ** 1.35
    mono = mono * env

    # Subtle L->R stereo glide
    pan = 0.35 + 0.30 * p
    left = mono * np.cos(pan * math.pi * 0.5)
    right = mono * np.sin(pan * math.pi * 0.5)
    return np.stack([left, right], axis=1) * 0.85


def synth_riser(duration=1.8, seed=11, rate=RATE):
    """Tension riser: rising pitched harmonic + bright noise swell."""
    np, signal = _load_dsp()
    rng = np.random.default_rng(seed)
    n = max(64, int(round(duration * rate)))
    t = np.linspace(0.0, duration, n, endpoint=False)
    p = t / max(duration, 1e-6)

    # Exponential pitch sweep 110Hz -> 660Hz
    freq = 110.0 * (6.0 ** (p ** 1.4))
    phase = 2.0 * np.pi * np.cumsum(freq) / rate
    tone = 0.5 * np.sin(phase) + 0.25 * np.sin(2.0 * phase) + 0.12 * np.sin(3.0 * phase)
    air = _butter_band(signal, rng.normal(0.0, 1.0, n), 1200, 6800, rate)
    env = (p ** 1.8) * np.minimum(1.0, (1.0 - p) * 28.0)
    mono = (0.55 * tone + 0.45 * air) * env
    # Subtle stereo shimmer
    detune = 0.25 * np.sin(phase * 1.004) * env
    return np.stack([mono + detune, mono - detune], axis=1) * 0.8


def synth_sub_drop(duration=1.2, seed=13, rate=RATE):
    """Cinematic sub-bass pitch drop (95Hz -> 32Hz) with punchy transient."""
    np, _ = _load_dsp()
    n = max(64, int(round(duration * rate)))
    t = np.linspace(0.0, duration, n, endpoint=False)
    freq = 32.0 + 63.0 * np.exp(-t * 4.2)
    phase = 2.0 * np.pi * np.cumsum(freq) / rate
    sub = np.sin(phase) * np.exp(-t * 2.4)
    click = np.sin(2.0 * np.pi * 180.0 * t) * np.exp(-t * 45.0) * 0.4
    attack = np.minimum(1.0, t / 0.006)
    mono = (sub + click) * attack * 0.9
    return np.stack([mono, mono], axis=1)


def synth_impact(duration=1.0, seed=17, rate=RATE):
    """Trailer-style punch: low boom + metallic mid + filtered noise tail."""
    np, signal = _load_dsp()
    rng = np.random.default_rng(seed)
    n = max(64, int(round(duration * rate)))
    t = np.linspace(0.0, duration, n, endpoint=False)
    boom = synth_sub_drop(duration, seed, rate)[:, 0]
    hit_l = _butter_band(signal, rng.normal(0.0, 1.0, n), 240, 2600, rate) * np.exp(-t * 6.5)
    hit_r = _butter_band(signal, rng.normal(0.0, 1.0, n), 240, 2600, rate) * np.exp(-t * 6.5)
    return np.stack([0.7 * boom + 0.5 * hit_l, 0.7 * boom + 0.5 * hit_r], axis=1)


def synth_click(duration=0.06, seed=19, rate=RATE):
    """Crisp UI / mechanical click."""
    np, signal = _load_dsp()
    rng = np.random.default_rng(seed)
    n = max(32, int(round(duration * rate)))
    t = np.linspace(0.0, duration, n, endpoint=False)
    burst = _butter_band(signal, rng.normal(0.0, 1.0, n), 1800, 7500, rate) * np.exp(-t * 140.0)
    ping = np.sin(2.0 * np.pi * 2400.0 * t) * np.exp(-t * 120.0) * 0.5
    mono = (burst + ping) * 0.85
    return np.stack([mono, mono], axis=1)


def synth_pop(duration=0.14, seed=23, rate=RATE):
    """Bubble / caption pop with upward pitch blip."""
    np, _ = _load_dsp()
    n = max(32, int(round(duration * rate)))
    t = np.linspace(0.0, duration, n, endpoint=False)
    freq = 320.0 + 520.0 * (1.0 - np.exp(-t * 40.0))
    phase = 2.0 * np.pi * np.cumsum(freq) / rate
    env = np.minimum(1.0, t / 0.004) * np.exp(-t * 32.0)
    mono = np.sin(phase) * env * 0.85
    return np.stack([mono, mono], axis=1)


def synth_chime(duration=1.1, seed=29, rate=RATE):
    """Warm major-9th bell chime for callouts and end cards."""
    np, _ = _load_dsp()
    n = max(64, int(round(duration * rate)))
    t = np.linspace(0.0, duration, n, endpoint=False)
    freqs = [523.25, 659.25, 783.99, 987.77, 1174.66]  # Cmaj9
    left = np.zeros(n)
    right = np.zeros(n)
    for i, f in enumerate(freqs):
        onset = i * 0.032
        dt = np.maximum(0.0, t - onset)
        active = (t >= onset).astype(np.float64)
        tone = (np.sin(2.0 * np.pi * f * dt) + 0.25 * np.sin(4.0 * np.pi * f * dt))
        env = active * np.minimum(1.0, dt / 0.008) * np.exp(-dt * (3.2 + i * 0.3))
        pan = 0.25 + 0.5 * (i / max(1, len(freqs) - 1))
        left += tone * env * math.cos(pan * math.pi * 0.5)
        right += tone * env * math.sin(pan * math.pi * 0.5)
    return np.stack([left, right], axis=1) * 0.35


def synth_tick(duration=0.04, seed=31, rate=RATE):
    """Subtle typewriter / code-reveal tick."""
    np, signal = _load_dsp()
    rng = np.random.default_rng(seed)
    n = max(32, int(round(duration * rate)))
    t = np.linspace(0.0, duration, n, endpoint=False)
    mono = _butter_band(signal, rng.normal(0.0, 1.0, n), 2800, 9000, rate) * np.exp(-t * 210.0)
    return np.stack([mono, mono], axis=1) * 0.75


def synth_wind(duration=6.0, seed=37, rate=RATE):
    """Organic swaying woodland wind (stereo decorrelated modulated pink-ish noise)."""
    np, signal = _load_dsp()
    rng = np.random.default_rng(seed)
    n = max(128, int(round(duration * rate)))
    t = np.linspace(0.0, duration, n, endpoint=False)
    lfo_l = 0.55 + 0.45 * np.sin(2.0 * np.pi * 0.19 * t + 0.4)
    lfo_r = 0.55 + 0.45 * np.sin(2.0 * np.pi * 0.23 * t + 1.9)
    n_l = _butter_band(signal, rng.normal(0.0, 1.0, n), 140, 1100, rate) * lfo_l
    n_r = _butter_band(signal, rng.normal(0.0, 1.0, n), 160, 1250, rate) * lfo_r
    fade = np.minimum(1.0, np.minimum(t / 0.6, (duration - t) / 0.6))
    return np.stack([n_l * fade, n_r * fade], axis=1) * 0.45


def synth_rain(duration=6.0, seed=41, rate=RATE):
    """Soft steady rain bed with subtle droplet ticks."""
    np, signal = _load_dsp()
    rng = np.random.default_rng(seed)
    n = max(128, int(round(duration * rate)))
    t = np.linspace(0.0, duration, n, endpoint=False)
    bed_l = _butter_band(signal, rng.normal(0.0, 1.0, n), 700, 6500, rate) * 0.25
    bed_r = _butter_band(signal, rng.normal(0.0, 1.0, n), 700, 6500, rate) * 0.25
    drops = int(duration * 18)
    for _ in range(drops):
        idx = int(rng.integers(0, max(1, n - 400)))
        pan = float(rng.uniform(0.1, 0.9))
        dt = np.arange(320) / rate
        drop = np.sin(2.0 * np.pi * rng.uniform(1400, 3600) * dt) * np.exp(-dt * 120.0) * 0.18
        bed_l[idx:idx + 320] += drop * math.cos(pan * math.pi * 0.5)
        bed_r[idx:idx + 320] += drop * math.sin(pan * math.pi * 0.5)
    fade = np.minimum(1.0, np.minimum(t / 0.5, (duration - t) / 0.5))
    return np.stack([bed_l * fade, bed_r * fade], axis=1)


def synth_room_tone(duration=4.0, seed=43, rate=RATE):
    """Quiet warm studio room tone (-42 dBFS) for natural voice splices."""
    np, signal = _load_dsp()
    rng = np.random.default_rng(seed)
    n = max(128, int(round(duration * rate)))
    l_ch = _butter_band(signal, rng.normal(0.0, 1.0, n), 60, 1400, rate) * 0.008
    r_ch = _butter_band(signal, rng.normal(0.0, 1.0, n), 60, 1400, rate) * 0.008
    return np.stack([l_ch, r_ch], axis=1)


GENERATORS = {
    "whoosh": (synth_whoosh, 0.65),
    "riser": (synth_riser, 1.8),
    "sub-drop": (synth_sub_drop, 1.2),
    "impact": (synth_impact, 1.0),
    "click": (synth_click, 0.06),
    "pop": (synth_pop, 0.14),
    "chime": (synth_chime, 1.1),
    "tick": (synth_tick, 0.04),
    "wind": (synth_wind, 6.0),
    "rain": (synth_rain, 6.0),
    "room-tone": (synth_room_tone, 4.0),
}


def render_cue_sheet(cues, total_duration, rate=RATE):
    """Render a list of `{"at": s, "kind": name, "duration": s, "gain_db": dB}` onto one stereo bus."""
    np, _ = _load_dsp()
    end_s = max([float(total_duration or 0.0)] + [
        float(c.get("at", 0.0)) + float(c.get("duration") or GENERATORS[c["kind"]][1])
        for c in cues if c.get("kind") in GENERATORS
    ] + [1.0])
    total_n = int(math.ceil(end_s * rate))
    bus = np.zeros((total_n, 2), dtype=np.float64)

    for idx, cue in enumerate(cues):
        kind = cue.get("kind")
        if kind not in GENERATORS:
            S.die(f"unknown foley kind '{kind}' — choose from: {', '.join(sorted(GENERATORS))}")
        fn, default_dur = GENERATORS[kind]
        dur = float(cue.get("duration") or default_dur)
        seed = int(cue.get("seed", 100 + idx))
        gain = 10.0 ** (float(cue.get("gain_db", 0.0)) / 20.0)
        clip = fn(duration=dur, seed=seed, rate=rate) * gain
        start_i = max(0, int(round(float(cue.get("at", 0.0)) * rate)))
        end_i = min(total_n, start_i + len(clip))
        if end_i > start_i:
            bus[start_i:end_i] += clip[:end_i - start_i]
    return bus


def detect_beats(wav_path, min_gap_s=0.35):
    """Lightweight spectral-flux onset/beat detector using only numpy + scipy."""
    np, signal = _load_dsp()
    import soundfile as sf
    audio, sr = sf.read(str(wav_path), dtype="float32", always_2d=True)
    mono = audio.mean(axis=1)
    f, t, zxx = signal.stft(mono, fs=sr, nperseg=1024, noverlap=512)
    mag = np.abs(zxx)
    # Focus on low/mid punch (40 Hz - 4 kHz) for rhythmic onsets
    band = (f >= 40) & (f <= 4000)
    flux = np.maximum(0.0, np.diff(mag[band], axis=1)).sum(axis=0)
    if flux.size == 0 or float(flux.max()) <= 0:
        return {"bpm": 0.0, "beats": []}
    flux = flux / float(flux.max())
    hop_s = float(t[1] - t[0]) if len(t) > 1 else (512.0 / sr)
    dist = max(1, int(round(min_gap_s / hop_s)))
    peaks, _ = signal.find_peaks(flux, height=0.22, distance=dist, prominence=0.10)
    beat_times = [round(float(t[p + 1]), 3) for p in peaks if p + 1 < len(t)]
    bpm = 0.0
    if len(beat_times) >= 3:
        diffs = np.diff(beat_times)
        med = float(np.median(diffs))
        if med > 0:
            bpm = round(60.0 / med, 1)
    return {"bpm": bpm, "beats": beat_times}


def cmd_sfx(args):
    fn, default_dur = GENERATORS[args.kind]
    dur = args.duration or default_dur
    stereo = fn(duration=dur, seed=args.seed, rate=RATE)
    gain = 10.0 ** (args.gain_db / 20.0)
    out = write_wav_stereo(args.output, stereo * gain, rate=RATE)
    print(f"✓ {out}  ({args.kind}, {dur:.2f}s, 48kHz 24-bit stereo)")
    return 0


def cmd_cues(args):
    spec = json.loads(Path(args.input).read_text(encoding="utf-8"))
    cues = spec.get("cues", spec) if isinstance(spec, dict) else spec
    dur = args.duration or (spec.get("duration") if isinstance(spec, dict) else None)
    bus = render_cue_sheet(cues, dur, rate=RATE)
    out = write_wav_stereo(args.output, bus, rate=RATE)
    print(f"✓ {out}  ({len(cues)} cues, {len(bus) / RATE:.2f}s, 48kHz 24-bit stereo)")
    return 0


def cmd_beats(args):
    src = Path(args.input)
    if not src.is_file():
        S.die(f"audio file not found: {src}")
    result = detect_beats(src, min_gap_s=args.min_gap)
    out = Path(args.output)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    print(f"✓ {out}  (~{result['bpm']} BPM, {len(result['beats'])} beat cues)")
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)

    p_sfx = sub.add_parser("sfx", help="synthesize one SFX or ambient bed")
    p_sfx.add_argument("kind", choices=sorted(GENERATORS))
    p_sfx.add_argument("-o", "--output", required=True, help="output .wav")
    p_sfx.add_argument("--duration", "-d", type=float, default=0.0)
    p_sfx.add_argument("--gain-db", type=float, default=0.0)
    p_sfx.add_argument("--seed", type=int, default=7)
    p_sfx.set_defaults(func=cmd_sfx)

    p_cues = sub.add_parser("cues", help="render a JSON cue sheet to one stereo SFX stem")
    p_cues.add_argument("-i", "--input", required=True, help="JSON cue sheet")
    p_cues.add_argument("-o", "--output", required=True, help="output .wav")
    p_cues.add_argument("--duration", "-d", type=float, default=0.0)
    p_cues.set_defaults(func=cmd_cues)

    p_beats = sub.add_parser("beats", help="detect beat/onset timestamps from music WAV/FLAC")
    p_beats.add_argument("-i", "--input", required=True)
    p_beats.add_argument("-o", "--output", required=True, help="output .json")
    p_beats.add_argument("--min-gap", type=float, default=0.35)
    p_beats.set_defaults(func=cmd_beats)

    args = ap.parse_args()
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
