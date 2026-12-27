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

"""Spin up reusable REAPER + OBS Studio recording & YouTube karaoke presets.

    # list saved studio presets
    python3 studio.py --list

    # 1. Acoustic Guitar (Line 1, nylon voicing) + Lead Vocals (Line 2, fan gate) + OBS 1080p30
    python3 studio.py acoustic-vocal --name my-song --open --obs

    # 2. YouTube karaoke track + OCR lyric markers + Cmd+Shift+V video + Line 2 vocal mic (+ OBS)
    python3 studio.py youtube-karaoke --url "https://www.youtube.com/watch?v=..." \\
        --name my-karaoke --tempo 98 --open --obs

    # 3. Produce & master a recorded karaoke vocal take natively inside REAPER
    python3 studio.py produce-karaoke --session out/my-karaoke --apply-live

    # 4. Install or recall the OBS Studio profile & scene collection standalone
    python3 studio.py setup-obs --video-dir out/my-song/video --launch

Presets live in `templates/sound/presets.json` so every REAPER FX chain, input
assignment, fan-rejection gate, nylon guitar voicing, YouTube OCR karaoke setup,
and OBS Studio profile can be recalled cleanly across sessions and machines.
"""

import argparse
import datetime as dt
import json
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import soundlib as S  # noqa: E402
import hostenv  # noqa: E402
import session as reaper_session  # noqa: E402

PRESETS_PATH = S.REPO_ROOT / "templates/sound/presets.json"


def load_presets(path=None):
    """Load saved studio presets from `templates/sound/presets.json`."""
    p = Path(path) if path else PRESETS_PATH
    if not p.is_file():
        S.die(f"studio presets file not found: {p}")
    return json.loads(p.read_text(encoding="utf-8"))


def slugify(text):
    """Turn a free-form session title into a safe directory/file slug."""
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "-", str(text or "").strip().lower()).strip("-")
    return cleaned or f"session-{dt.date.today().isoformat()}"


def choose_camera(cameras, requested=None, preference=None):
    """Pick the best connected camera matching `--camera` or preset preference order."""
    if requested:
        low = requested.strip().lower()
        for cam in cameras:
            if cam.get("name", "").lower() == low or cam.get("uid", "").lower() == low:
                return cam
        for cam in cameras:
            if low in cam.get("name", "").lower():
                return cam
        return {"name": requested.strip(), "uid": "", "model": ""}

    for wanted in (preference or []):
        low = wanted.lower()
        for cam in cameras:
            if cam.get("name", "").lower() == low:
                return cam
        for cam in cameras:
            if low in cam.get("name", "").lower():
                return cam

    if cameras:
        return cameras[0]
    fallback_name = (preference or ["OBSBOT Tiny 2"])[0]
    return {"name": fallback_name, "uid": "", "model": ""}


def build_obs_profile_ini(obs_cfg, video_dir):
    """Render an OBS Studio `basic.ini` profile (no OAuth tokens or secrets)."""
    width = int(obs_cfg.get("width", 1920))
    height = int(obs_cfg.get("height", 1080))
    fps = int(obs_cfg.get("fps", 30))
    rec_fmt = obs_cfg.get("rec_format", "hybrid_mp4")
    rec_qual = obs_cfg.get("rec_quality", "HQ")
    abitrate = int(obs_cfg.get("audio_bitrate_kbps", 320))
    srate = int(obs_cfg.get("sample_rate", S.RATE))
    encoder = hostenv.obs_hw_video_encoder()
    profile_name = obs_cfg.get("profile_name", "Acoustic-Vocal-Studio")

    lines = [
        "[General]",
        f"Name={profile_name}",
        "",
        "[Output]",
        "Mode=Simple",
        "FilenameFormatting=take-%CCYY-%MM-%DD_%hh-%mm-%ss",
        "DelayEnable=false",
        "DelaySec=20",
        "DelayPreserve=true",
        "Reconnect=true",
        "RetryDelay=2",
        "MaxRetries=25",
        "BindIP=default",
        "IPFamily=IPv4+IPv6",
        "NewSocketLoopEnable=false",
        "LowLatencyEnable=false",
        "",
        "[SimpleOutput]",
        f"FilePath={Path(video_dir).resolve()}",
        f"RecFormat2={rec_fmt}",
        "VBitrate=12000",
        f"ABitrate={abitrate}",
        "Preset=veryfast",
        f"RecQuality={rec_qual}",
        "RecRB=false",
        "RecRBTime=20",
        "RecRBSize=512",
        "RecRBPrefix=Replay",
        "StreamAudioEncoder=aac",
        "RecAudioEncoder=aac",
        "RecTracks=1",
        f"StreamEncoder={encoder}",
        f"RecEncoder={encoder}",
        "",
        "[Video]",
        f"BaseCX={width}",
        f"BaseCY={height}",
        f"OutputCX={width}",
        f"OutputCY={height}",
        "FPSType=0",
        f"FPSCommon={fps}",
        f"FPSInt={fps}",
        f"FPSNum={fps}",
        "FPSDen=1",
        "ScaleType=bicubic",
        "ColorFormat=NV12",
        "ColorSpace=709",
        "ColorRange=Partial",
        "SdrWhiteLevel=300",
        "HdrNominalPeakLevel=1000",
        "",
        "[Audio]",
        "MonitoringDeviceId=default",
        "MonitoringDeviceName=Default",
        f"SampleRate={srate}",
        "ChannelSetup=Stereo",
        "MeterDecayRate=23.53",
        "PeakMeterType=0",
    ]
    return "\n".join(lines) + "\n"


def build_obs_scene_json(obs_cfg, camera):
    """Build an OBS Studio scene collection JSON for camera + scratch sync audio."""
    width = float(obs_cfg.get("width", 1920))
    height = float(obs_cfg.get("height", 1080))
    cam_name = camera.get("name") or "Camera"
    cam_uid = camera.get("uid") or ""
    cam_source_id = hostenv.obs_camera_source_id()
    audio_source_id = hostenv.obs_audio_source_id()
    collection_name = obs_cfg.get("collection_name", "Acoustic-Vocal-Studio")
    scene_name = f"Performance Cam ({cam_name})"

    if cam_source_id == "macos-avcapture":
        cam_settings = {
            "device": cam_uid,
            "device_name": cam_name,
            "use_preset": True,
            "preset": obs_cfg.get("camera_preset", "AVCaptureSessionPreset1920x1080"),
        }
    else:
        cam_settings = {"input": cam_uid or "/dev/video0"}

    return {
        "AuxAudioDevice1": {
            "prev_ver": 536870913,
            "name": obs_cfg.get("scratch_audio_name", "Volt 276 (Scratch Sync Audio)"),
            "uuid": "b1a7c4e2-3d19-4f8a-9c52-8e4f1a2b3c4d",
            "id": audio_source_id,
            "versioned_id": audio_source_id,
            "settings": {
                "device_id": obs_cfg.get("scratch_audio_device_id", "default"),
            },
            "mixers": 255,
            "sync": 0,
            "flags": 0,
            "volume": 1.0,
            "balance": 0.5,
            "enabled": True,
            "muted": False,
            "push-to-mute": False,
            "push-to-mute-delay": 0,
            "push-to-talk": False,
            "push-to-talk-delay": 0,
            "hotkeys": {
                "libobs.mute": [],
                "libobs.unmute": [],
                "libobs.push-to-mute": [],
                "libobs.push-to-talk": [],
            },
            "deinterlace_mode": 0,
            "deinterlace_field_order": 0,
            "monitoring_type": int(obs_cfg.get("scratch_audio_monitoring", 0)),
            "private_settings": {},
        },
        "current_scene": scene_name,
        "current_program_scene": scene_name,
        "scene_order": [{"name": scene_name}],
        "name": collection_name,
        "sources": [
            {
                "prev_ver": 536870913,
                "name": scene_name,
                "uuid": "c2b8d5f3-4e2a-4a9b-8d63-9f5a2b3c4d5e",
                "id": "scene",
                "versioned_id": "scene",
                "settings": {
                    "id_counter": 1,
                    "custom_size": False,
                    "items": [
                        {
                            "name": cam_name,
                            "source_uuid": "d3c9e6a4-5f3b-4b0c-9e74-0a6b3c4d5e6f",
                            "visible": True,
                            "locked": False,
                            "rot": 0.0,
                            "scale_ref": {"x": width, "y": height},
                            "align": 5,
                            "bounds_type": 2,
                            "bounds_align": 0,
                            "bounds_crop": False,
                            "crop_left": 0,
                            "crop_top": 0,
                            "crop_right": 0,
                            "crop_bottom": 0,
                            "id": 1,
                            "group_item_backup": False,
                            "pos": {"x": 0.0, "y": 0.0},
                            "scale": {"x": 1.0, "y": 1.0},
                            "bounds": {"x": width, "y": height},
                            "scale_filter": "disable",
                            "blend_method": "default",
                            "blend_type": "normal",
                            "show_transition": {"duration": 0},
                            "hide_transition": {"duration": 0},
                            "private_settings": {},
                        }
                    ],
                },
                "mixers": 0,
                "sync": 0,
                "flags": 0,
                "volume": 1.0,
                "balance": 0.5,
                "enabled": True,
                "muted": False,
                "push-to-mute": False,
                "push-to-mute-delay": 0,
                "push-to-talk": False,
                "push-to-talk-delay": 0,
                "hotkeys": {},
                "deinterlace_mode": 0,
                "deinterlace_field_order": 0,
                "monitoring_type": 0,
                "canvas_uuid": "6c69626f-6273-4c00-9d88-c5136d61696e",
                "private_settings": {},
            },
            {
                "prev_ver": 536870913,
                "name": cam_name,
                "uuid": "d3c9e6a4-5f3b-4b0c-9e74-0a6b3c4d5e6f",
                "id": cam_source_id,
                "versioned_id": cam_source_id,
                "settings": cam_settings,
                "mixers": 255,
                "sync": 0,
                "flags": 0,
                "volume": 1.0,
                "balance": 0.5,
                "enabled": True,
                "muted": False,
                "push-to-mute": False,
                "push-to-mute-delay": 0,
                "push-to-talk": False,
                "push-to-talk-delay": 0,
                "hotkeys": {},
                "deinterlace_mode": 0,
                "deinterlace_field_order": 0,
                "monitoring_type": 0,
                "private_settings": {},
            },
        ],
        "groups": [],
        "quick_transitions": [
            {"name": "Cut", "duration": 300, "hotkeys": [], "id": 1, "fade_to_black": False},
            {"name": "Fade", "duration": 300, "hotkeys": [], "id": 2, "fade_to_black": False},
        ],
        "transitions": [],
        "saved_projectors": [],
        "canvases": [],
        "current_transition": "Fade",
        "transition_duration": 300,
        "preview_locked": False,
        "scaling_enabled": True,
        "scaling_level": 0,
        "scaling_off_x": 0.0,
        "scaling_off_y": 0.0,
        "virtual-camera": {"type2": 3},
        "modules": {"scripts-tool": []},
        "resolution": {"x": int(width), "y": int(height)},
        "version": 2,
    }


def _lua_common_helpers():
    return """local function db_to_gain(db)
  return 10.0 ^ (db / 20.0)
end

local function parse_fmt_num(fmt)
  if not fmt then return nil end
  if string.find(fmt, "%-inf") then return -150.0 end
  if string.find(fmt, "inf") then return 1e9 end
  local num = string.match(fmt, "[-+]?%d+%.?%d*")
  return num and tonumber(num) or nil
end

local function set_norm_target(tr, fx, param_idx, target)
  reaper.TrackFX_SetParamNormalized(tr, fx, param_idx, 0.0)
  local _, f0 = reaper.TrackFX_GetFormattedParamValue(tr, fx, param_idx, "")
  reaper.TrackFX_SetParamNormalized(tr, fx, param_idx, 1.0)
  local _, f1 = reaper.TrackFX_GetFormattedParamValue(tr, fx, param_idx, "")
  local v0 = parse_fmt_num(f0) or -150.0
  local v1 = parse_fmt_num(f1) or 1e9
  local asc = (v1 >= v0)
  local lo, hi = 0.0, 1.0
  for _ = 1, 24 do
    local mid = (lo + hi) * 0.5
    reaper.TrackFX_SetParamNormalized(tr, fx, param_idx, mid)
    local _, fm = reaper.TrackFX_GetFormattedParamValue(tr, fx, param_idx, "")
    local vm = parse_fmt_num(fm)
    if vm == nil then
      hi = mid
    elseif asc then
      if vm < target then lo = mid else hi = mid end
    else
      if vm > target then lo = mid else hi = mid end
    end
  end
end

local function find_fx_by_substr(tr, substr)
  local cnt = reaper.TrackFX_GetCount(tr)
  for i = 0, cnt - 1 do
    local _, name = reaper.TrackFX_GetFXName(tr, i, "")
    if string.find(string.lower(name), string.lower(substr), 1, true) then
      return i
    end
  end
  return -1
end

local function ensure_fx_at(tr, fx_ident, match_substr, target_slot, display_name)
  local idx = find_fx_by_substr(tr, match_substr)
  if idx < 0 then
    idx = reaper.TrackFX_AddByName(tr, fx_ident, false, -1000 - target_slot)
  elseif idx ~= target_slot then
    reaper.TrackFX_CopyToTrack(tr, idx, tr, target_slot, true)
    idx = target_slot
  end
  if idx >= 0 and display_name then
    reaper.TrackFX_SetNamedConfigParm(tr, idx, "renamed_name", display_name)
  end
  return idx
end

local function set_eq(tr, fx, hpf_hz, ls_hz, ls_db, b1_hz, b1_db, b1_bw, b2_hz, b2_db, b2_bw, hs_hz, hs_db, hs_bw)
  if hpf_hz and hpf_hz > 0 then
    reaper.TrackFX_SetEQBandEnabled(tr, fx, 0, 0, true)
    reaper.TrackFX_SetEQParam(tr, fx, 0, 0, 0, hpf_hz, false)
    reaper.TrackFX_SetEQParam(tr, fx, 0, 0, 1, 1.0, false)
    reaper.TrackFX_SetEQParam(tr, fx, 0, 0, 2, 1.4, false)
  else
    reaper.TrackFX_SetEQBandEnabled(tr, fx, 0, 0, false)
  end
  reaper.TrackFX_SetEQBandEnabled(tr, fx, 1, 0, true)
  reaper.TrackFX_SetEQParam(tr, fx, 1, 0, 0, ls_hz, false)
  reaper.TrackFX_SetEQParam(tr, fx, 1, 0, 1, db_to_gain(ls_db), false)
  reaper.TrackFX_SetEQParam(tr, fx, 1, 0, 2, 1.0, false)

  reaper.TrackFX_SetEQBandEnabled(tr, fx, 2, 0, true)
  reaper.TrackFX_SetEQParam(tr, fx, 2, 0, 0, b1_hz, false)
  reaper.TrackFX_SetEQParam(tr, fx, 2, 0, 1, db_to_gain(b1_db), false)
  reaper.TrackFX_SetEQParam(tr, fx, 2, 0, 2, b1_bw, false)

  reaper.TrackFX_SetEQBandEnabled(tr, fx, 2, 1, true)
  reaper.TrackFX_SetEQParam(tr, fx, 2, 1, 0, b2_hz, false)
  reaper.TrackFX_SetEQParam(tr, fx, 2, 1, 1, db_to_gain(b2_db), false)
  reaper.TrackFX_SetEQParam(tr, fx, 2, 1, 2, b2_bw, false)

  reaper.TrackFX_SetEQBandEnabled(tr, fx, 4, 0, true)
  reaper.TrackFX_SetEQParam(tr, fx, 4, 0, 0, hs_hz, false)
  reaper.TrackFX_SetEQParam(tr, fx, 4, 0, 1, db_to_gain(hs_db), false)
  reaper.TrackFX_SetEQParam(tr, fx, 4, 0, 2, hs_bw or 1.2, false)
end

local function tune_reagate(tr, fx, thresh_db, attack_ms, hold_ms, release_ms, hp_hz, lp_hz, dry_db, hyst_db, enabled)
  set_norm_target(tr, fx, 0, thresh_db)
  set_norm_target(tr, fx, 1, attack_ms)
  set_norm_target(tr, fx, 2, release_ms)
  set_norm_target(tr, fx, 3, 0.0)
  set_norm_target(tr, fx, 4, hold_ms)
  set_norm_target(tr, fx, 5, lp_hz)
  set_norm_target(tr, fx, 6, hp_hz)
  set_norm_target(tr, fx, 9, dry_db)
  set_norm_target(tr, fx, 10, 0.0)
  set_norm_target(tr, fx, 12, hyst_db)
  reaper.TrackFX_SetEnabled(tr, fx, enabled)
end

local function tune_reacomp(tr, fx, thresh_db, ratio, attack_ms, release_ms, knee_db, enabled)
  set_norm_target(tr, fx, 0, thresh_db)
  set_norm_target(tr, fx, 1, ratio)
  set_norm_target(tr, fx, 2, attack_ms)
  set_norm_target(tr, fx, 3, release_ms)
  set_norm_target(tr, fx, 4, 0.0)
  set_norm_target(tr, fx, 14, knee_db)
  reaper.TrackFX_SetEnabled(tr, fx, enabled)
end
"""


def build_acoustic_vocal_rpp(preset_cfg, guitar_input=1, vocal_input=2,
                             guitar_style="nylon", tempo=None, monitoring=True,
                             gate_enabled=True, title="Acoustic + Vocal Session"):
    """Build the 3-track Acoustic Guitar + Lead Vocals + Comfort Reverb `.rpp` text."""
    r = preset_cfg["reaper"]
    sr = int(r.get("sample_rate", S.RATE))
    bpm = float(tempo if tempo is not None else r.get("tempo", 100.0))
    mon = 1 if monitoring else 0
    g_idx = max(0, int(guitar_input) - 1)
    v_idx = max(0, int(vocal_input) - 1)
    g_voicing = r["guitar"]["voicings"][guitar_style]
    v_cfg = r["vocals"]
    rev_cfg = r["reverb_bus"]

    g_send = reaper_session.db_to_linear_gain(r["guitar"]["reverb_send_db"])
    v_send = reaper_session.db_to_linear_gain(v_cfg["reverb_send_db"])
    rev_vol = reaper_session.db_to_linear_gain(rev_cfg["volume_db"])

    gate_lib = hostenv.reaper_native_vst_lib("reagate")
    eq_lib = hostenv.reaper_native_vst_lib("reaeq")
    comp_lib = hostenv.reaper_native_vst_lib("reacomp")
    verb_lib = hostenv.reaper_native_vst_lib("reaverbate")
    gate_bypass = 0 if gate_enabled else 1
    trans_bypass = 0 if g_voicing["transient"]["enabled"] else 1
    gcomp_bypass = 0 if g_voicing["comp"]["enabled"] else 1
    vcomp_bypass = 0 if v_cfg["comp"]["enabled"] else 1
    trans = g_voicing["transient"]

    lines = [
        '<REAPER_PROJECT 0.1 "7.0" 0',
        "  <NOTES 0 0",
        f"    |{title} (Acoustic + Vocal Preset: {guitar_style})",
        "    |",
        f"    |INPUT ROUTING ({sr} Hz / 24-bit WAV -> recordings/):",
        f"    |  Track 1: Acoustic Guitar (Line {guitar_input}) -> Mono Input {guitar_input} [ARMED, Monitoring {'ON' if monitoring else 'OFF'}]",
        f"    |  Track 2: Lead Vocals (Line {vocal_input})     -> Mono Input {vocal_input} [ARMED, Monitoring {'ON' if monitoring else 'OFF'}]",
        "    |  Track 3: Comfort Reverb Bus       -> Subtle monitoring room plate (Mute for 100% dry)",
        "    |",
        "    |TIPS:",
        "    |  - Leave 2-3s of room silence before playing so post-take spectral denoise has a fingerprint.",
        "    |  - Press Cmd+R to record raw dry 24-bit WAV stems (track FX are non-destructive).",
        "    |  - If using OBS Studio, start OBS first, press Cmd+R in REAPER, and clap once in frame.",
        "  >",
        "  RIPPLE 0",
        '  RECORD_PATH "recordings" ""',
        "  <RECORD_CFG",
        f"    {r.get('record_cfg_b64', 'ZXZhdxgAAQ==')}",
        "  >",
        f"  SAMPLERATE {sr} 0 0",
        f"  TEMPO {bpm:g} 4 4",
        "  <METRONOME 6 2",
        "    VOL 0.25 0.125",
        "    BEATLEN 4",
        "    FREQ 1760 880 1",
        '    SAMPLES "" "" "" ""',
        "    SPLIGNORE 0 0",
        '    SPLDEF 2 660 "" 0 ""',
        '    SPLDEF 3 440 "" 0 ""',
        "    PATTERN 0 169",
        "    PATTERNSTR ABBB",
        "    MULT 1",
        "  >",
        "  MASTER_VOLUME 1 0 -1 -1 1",
        "  MASTER_FX 1",
        "  <MASTERFXLIST",
        "    SHOW 0",
        "    LASTSEL 0",
        "    DOCKED 0",
        "    BYPASS 0 0 0",
        '    <JS loser/masterLimiter ""',
        "      -1 200 100 0 250 -1 0 - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - -",
        "    >",
        "    BYPASS 0 0 0",
        '    <JS analysis/loudness_meter ""',
        "      1 0 0 2 1 1 1 1 -14 -9 1 0 0 1.8 0 0 - - - - - - - - - - - - - 0 -150 0 -150 -150 0 0 - - - - - - - - - - - - - - - - - - - - - - - - - - - -",
        "    >",
        "  >",
        # Track 1: Acoustic Guitar
        "  <TRACK",
        f'    NAME "Acoustic Guitar (Line {guitar_input})"',
        "    VOLPAN 1.000000 0 -1 -1 1",
        "    MUTESOLO 0 0 0",
        f"    REC 1 {g_idx} {mon} 0 0 0 0 0",
        "    NCHAN 2",
        "    FX 1",
        "    MAINSEND 1 0",
        "    <FXCHAIN",
        "      SHOW 0",
        "      LASTSEL 0",
        "      DOCKED 0",
        f"      BYPASS {gate_bypass} 0 0",
        f'      <VST "VST: ReaGate (Cockos) - Fan & Room Gate" {gate_lib} 0 "" {reaper_session.REAGATE_VST_ID} ""',
        *[f"        {ln}" for ln in reaper_session.REAGATE_STATE_B64],
        "      >",
        f"      BYPASS {trans_bypass} 0 0",
        '      <JS loser/TransientController "JS: Transient Controller - Nylon Soft Pluck"',
        f"        {trans['attack_pct']:g} {trans['sustain_pct']:g} {trans['output_db']:g} - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - - -",
        "      >",
        "      BYPASS 0 0 0",
        f'      <VST "{g_voicing["eq_label"]}" {eq_lib} 0 "" {reaper_session.REAEQ_VST_ID} ""',
        *[f"        {ln}" for ln in reaper_session.REAEQ_STATE_B64],
        "      >",
        f"      BYPASS {gcomp_bypass} 0 0",
        f'      <VST "{g_voicing["comp_label"]}" {comp_lib} 0 "" {reaper_session.REACOMP_VST_ID} ""',
        *[f"        {ln}" for ln in reaper_session.REACOMP_STATE_B64],
        "      >",
        "    >",
        "  >",
        # Track 2: Lead Vocals
        "  <TRACK",
        f'    NAME "Lead Vocals (Line {vocal_input})"',
        "    VOLPAN 1.000000 0 -1 -1 1",
        "    MUTESOLO 0 0 0",
        f"    REC 1 {v_idx} {mon} 0 0 0 0 0",
        "    NCHAN 2",
        "    FX 1",
        "    MAINSEND 1 0",
        "    <FXCHAIN",
        "      SHOW 0",
        "      LASTSEL 0",
        "      DOCKED 0",
        f"      BYPASS {gate_bypass} 0 0",
        f'      <VST "VST: ReaGate (Cockos) - Vocal Fan & Room Gate" {gate_lib} 0 "" {reaper_session.REAGATE_VST_ID} ""',
        *[f"        {ln}" for ln in reaper_session.REAGATE_STATE_B64],
        "      >",
        "      BYPASS 0 0 0",
        f'      <VST "{v_cfg["eq_label"]}" {eq_lib} 0 "" {reaper_session.REAEQ_VST_ID} ""',
        *[f"        {ln}" for ln in reaper_session.REAEQ_STATE_B64],
        "      >",
        f"      BYPASS {vcomp_bypass} 0 0",
        f'      <VST "{v_cfg["comp_label"]}" {comp_lib} 0 "" {reaper_session.REACOMP_VST_ID} ""',
        *[f"        {ln}" for ln in reaper_session.REACOMP_STATE_B64],
        "      >",
        "    >",
        "  >",
        # Track 3: Comfort Reverb Bus
        "  <TRACK",
        f'    NAME "{rev_cfg["name"]}"',
        f"    VOLPAN {rev_vol:.6f} 0 -1 -1 1",
        "    MUTESOLO 0 0 0",
        "    REC 0 0 0 0 0 0 0 0",
        "    NCHAN 2",
        "    FX 1",
        "    MAINSEND 1 0",
        f"    AUXRECV 0 0 {g_send:.6f} 0 0 0 0 0 0 -1:U 0 -1 ''",
        f"    AUXRECV 1 0 {v_send:.6f} 0 0 0 0 0 0 -1:U 0 -1 ''",
        "    <FXCHAIN",
        "      SHOW 0",
        "      LASTSEL 0",
        "      DOCKED 0",
        "      BYPASS 0 0 0",
        f'      <VST "VST: ReaVerbate (Cockos) - Intimate Room Plate" {verb_lib} 0 "" {reaper_session.REAVERBATE_VST_ID} ""',
        *[f"        {ln}" for ln in reaper_session.REAVERBATE_STATE_B64],
        "      >",
        "      BYPASS 0 0 0",
        f'      <VST "VST: ReaEQ (Cockos) - Warm Reverb Filter" {eq_lib} 0 "" {reaper_session.REAEQ_VST_ID} ""',
        *[f"        {ln}" for ln in reaper_session.REAEQ_STATE_B64],
        "      >",
        "    >",
        "  >",
        ">",
    ]
    return "\n".join(lines) + "\n"


def build_acoustic_vocal_lua(rpp_path, report_path, preset_cfg, guitar_input=1,
                             vocal_input=2, guitar_style="nylon", monitoring=True,
                             gate_enabled=True):
    """Build the ReaScript that configures live FX parameters & writes setup-report.txt."""
    r = preset_cfg["reaper"]
    g = r["guitar"]
    gv = g["voicings"][guitar_style]
    gg = g["gate"]
    geq = gv["eq"]
    gcomp = gv["comp"]
    gtrans = gv["transient"]
    v = r["vocals"]
    vg = v["gate"]
    veq = v["eq"]
    vcomp = v["comp"]
    rev = r["reverb_bus"]
    req = rev["eq"]

    rpp_esc = json.dumps(str(Path(rpp_path).resolve()))
    rep_esc = json.dumps(str(Path(report_path).resolve()))
    g_idx = max(0, int(guitar_input) - 1)
    v_idx = max(0, int(vocal_input) - 1)
    mon = 1 if monitoring else 0
    gate_b = "true" if gate_enabled else "false"
    trans_b = "true" if gtrans["enabled"] else "false"
    gcomp_b = "true" if gcomp["enabled"] else "false"
    vcomp_b = "true" if vcomp["enabled"] else "false"

    return f"""-- Generated by creative-stack /sound studio.py (preset: acoustic-vocal/{guitar_style})
local rpp_path = {rpp_esc}
local report_path = {rep_esc}

reaper.Main_openProject("noprompt:" .. rpp_path)

{_lua_common_helpers()}
-- Track 1: Acoustic Guitar (Line {guitar_input})
local gtr_tr = reaper.GetTrack(0, 0)
if gtr_tr then
  reaper.SetTrackColor(gtr_tr, reaper.ColorToNative({g['color_rgb'][0]}, {g['color_rgb'][1]}, {g['color_rgb'][2]}))
  reaper.SetMediaTrackInfo_Value(gtr_tr, "I_RECARM", 1)
  reaper.SetMediaTrackInfo_Value(gtr_tr, "I_RECINPUT", {g_idx})
  reaper.SetMediaTrackInfo_Value(gtr_tr, "I_RECMON", {mon})
  reaper.SetMediaTrackInfo_Value(gtr_tr, "I_RECMODE", 0)
  tune_reagate(gtr_tr, 0, {gg['threshold_db']}, {gg['attack_ms']}, {gg['hold_ms']}, {gg['release_ms']}, {gg['hipass_hz']}, {gg['lowpass_hz']}, {gg['dry_db']}, {gg['hysteresis_db']}, {gate_b})
  reaper.TrackFX_SetParam(gtr_tr, 1, 0, {gtrans['attack_pct']})
  reaper.TrackFX_SetParam(gtr_tr, 1, 1, {gtrans['sustain_pct']})
  reaper.TrackFX_SetParam(gtr_tr, 1, 2, {gtrans['output_db']})
  reaper.TrackFX_SetEnabled(gtr_tr, 1, {trans_b})
  set_eq(gtr_tr, 2, {geq['hpf_hz']}, {geq['low_shelf_hz']}, {geq['low_shelf_db']}, {geq['band1_hz']}, {geq['band1_db']}, {geq['band1_bw']}, {geq['band2_hz']}, {geq['band2_db']}, {geq['band2_bw']}, {geq['high_shelf_hz']}, {geq['high_shelf_db']}, {geq['high_shelf_bw']})
  tune_reacomp(gtr_tr, 3, {gcomp['threshold_db']}, {gcomp['ratio']}, {gcomp['attack_ms']}, {gcomp['release_ms']}, {gcomp['knee_db']}, {gcomp_b})
end

-- Track 2: Lead Vocals (Line {vocal_input})
local vox_tr = reaper.GetTrack(0, 1)
if vox_tr then
  reaper.SetTrackColor(vox_tr, reaper.ColorToNative({v['color_rgb'][0]}, {v['color_rgb'][1]}, {v['color_rgb'][2]}))
  reaper.SetMediaTrackInfo_Value(vox_tr, "I_RECARM", 1)
  reaper.SetMediaTrackInfo_Value(vox_tr, "I_RECINPUT", {v_idx})
  reaper.SetMediaTrackInfo_Value(vox_tr, "I_RECMON", {mon})
  reaper.SetMediaTrackInfo_Value(vox_tr, "I_RECMODE", 0)
  tune_reagate(vox_tr, 0, {vg['threshold_db']}, {vg['attack_ms']}, {vg['hold_ms']}, {vg['release_ms']}, {vg['hipass_hz']}, {vg['lowpass_hz']}, {vg['dry_db']}, {vg['hysteresis_db']}, {gate_b})
  set_eq(vox_tr, 1, {veq['hpf_hz']}, {veq['low_shelf_hz']}, {veq['low_shelf_db']}, {veq['band1_hz']}, {veq['band1_db']}, {veq['band1_bw']}, {veq['band2_hz']}, {veq['band2_db']}, {veq['band2_bw']}, {veq['high_shelf_hz']}, {veq['high_shelf_db']}, {veq['high_shelf_bw']})
  tune_reacomp(vox_tr, 2, {vcomp['threshold_db']}, {vcomp['ratio']}, {vcomp['attack_ms']}, {vcomp['release_ms']}, {vcomp['knee_db']}, {vcomp_b})
end

-- Track 3: Comfort Reverb Bus
local rev_tr = reaper.GetTrack(0, 2)
if rev_tr then
  reaper.SetTrackColor(rev_tr, reaper.ColorToNative({rev['color_rgb'][0]}, {rev['color_rgb'][1]}, {rev['color_rgb'][2]}))
  reaper.TrackFX_SetParam(rev_tr, 0, 0, 1.0)
  reaper.TrackFX_SetParam(rev_tr, 0, 1, 0.0)
  reaper.TrackFX_SetParam(rev_tr, 0, 2, {rev['room_size']})
  reaper.TrackFX_SetParam(rev_tr, 0, 3, {rev['dampening']})
  reaper.TrackFX_SetParam(rev_tr, 0, 4, {rev['width']})
  reaper.TrackFX_SetParam(rev_tr, 0, 5, {rev['predelay_norm']})
  set_eq(rev_tr, 1, {req['hpf_hz']}, {req['low_shelf_hz']}, {req['low_shelf_db']}, {req['band1_hz']}, {req['band1_db']}, {req['band1_bw']}, {req['band2_hz']}, {req['band2_db']}, {req['band2_bw']}, {req['high_shelf_hz']}, {req['high_shelf_db']}, {req['high_shelf_bw']})
end

reaper.Main_SaveProject(0, false)

local f = io.open(report_path, "w")
local function log(line)
  if f then f:write(line .. "\\n") end
end
local ok_in, dev_in = reaper.GetAudioDeviceInfo("IDENT_IN")
local ok_sr, dev_sr = reaper.GetAudioDeviceInfo("SRATE")
local ok_bs, dev_bs = reaper.GetAudioDeviceInfo("BSIZE")
log(string.format("AUDIO: %s | %s Hz | %s samples", ok_in and dev_in or "?", ok_sr and dev_sr or "?", ok_bs and dev_bs or "?"))
for i = 0, reaper.CountTracks(0) - 1 do
  local tr = reaper.GetTrack(0, i)
  local _, name = reaper.GetTrackName(tr)
  local arm = math.floor(reaper.GetMediaTrackInfo_Value(tr, "I_RECARM"))
  local rin = math.floor(reaper.GetMediaTrackInfo_Value(tr, "I_RECINPUT"))
  local rmon = math.floor(reaper.GetMediaTrackInfo_Value(tr, "I_RECMON"))
  log(string.format("Track %d: %s | ARM=%d | INPUT=%d | MON=%d | FX=%d", i + 1, name, arm, rin, rmon, reaper.TrackFX_GetCount(tr)))
end
if f then f:close() end
"""


def build_karaoke_track_setup_lua(rpp_path, report_path, karaoke_cfg,
                                  vocal_input=2, monitoring=True,
                                  gate_enabled=True):
    """Build the ReaScript that configures Track 1 on a YouTube karaoke session.

    Sets `I_RECINPUT` to the requested vocal mic channel (default Line 2 -> 1),
    attaches the zero-latency `ReaGate` fan/room noise gate and `ReaEQ` HPF,
    saves the `.rpp`, and verifies the live state in `report_path`.
    """
    r = karaoke_cfg["reaper"]
    vg = r["vocal_gate"]
    veq = r["vocal_eq"]
    v_idx = max(0, int(vocal_input) - 1)
    mon = 1 if monitoring else 0
    gate_b = "true" if gate_enabled else "false"
    rpp_esc = json.dumps(str(Path(rpp_path).resolve()))
    rep_esc = json.dumps(str(Path(report_path).resolve()))

    return f"""-- Generated by creative-stack /sound studio.py (preset: youtube-karaoke)
local rpp_path = {rpp_esc}
local report_path = {rep_esc}

reaper.Main_openProject("noprompt:" .. rpp_path)

{_lua_common_helpers()}
-- Track 1: Lead Vocals (Line {vocal_input})
local vox_tr = reaper.GetTrack(0, 0)
if vox_tr then
  reaper.GetSetMediaTrackInfo_String(vox_tr, "P_NAME", "Lead Vocals (Line {vocal_input})", true)
  reaper.SetTrackColor(vox_tr, reaper.ColorToNative(58, 150, 205))
  reaper.SetMediaTrackInfo_Value(vox_tr, "I_RECARM", 1)
  reaper.SetMediaTrackInfo_Value(vox_tr, "I_RECINPUT", {v_idx})
  reaper.SetMediaTrackInfo_Value(vox_tr, "I_RECMON", {mon})
  reaper.SetMediaTrackInfo_Value(vox_tr, "I_RECMODE", 0)
  local gfx = ensure_fx_at(vox_tr, "VST: ReaGate (Cockos)", "reagate", 0, "VST: ReaGate (Cockos) - Vocal Fan & Room Gate")
  if gfx >= 0 then
    tune_reagate(vox_tr, gfx, {vg['threshold_db']}, {vg['attack_ms']}, {vg['hold_ms']}, {vg['release_ms']}, {vg['hipass_hz']}, {vg['lowpass_hz']}, {vg['dry_db']}, {vg['hysteresis_db']}, {gate_b})
  end
  local efx = ensure_fx_at(vox_tr, "VST: ReaEQ (Cockos)", "reaeq", 1, "VST: ReaEQ (Cockos) - Vocal Fan HPF & Clarity")
  if efx >= 0 then
    set_eq(vox_tr, efx, {veq['hpf_hz']}, {veq['low_shelf_hz']}, {veq['low_shelf_db']}, {veq['band1_hz']}, {veq['band1_db']}, {veq['band1_bw']}, {veq['band2_hz']}, {veq['band2_db']}, {veq['band2_bw']}, {veq['high_shelf_hz']}, {veq['high_shelf_db']}, {veq['high_shelf_bw']})
  end
end

reaper.Main_SaveProject(0, false)

local f = io.open(report_path, "w")
local function log(line)
  if f then f:write(line .. "\\n") end
end
for i = 0, reaper.CountTracks(0) - 1 do
  local tr = reaper.GetTrack(0, i)
  local _, name = reaper.GetTrackName(tr)
  local arm = math.floor(reaper.GetMediaTrackInfo_Value(tr, "I_RECARM"))
  local rin = math.floor(reaper.GetMediaTrackInfo_Value(tr, "I_RECINPUT"))
  local rmon = math.floor(reaper.GetMediaTrackInfo_Value(tr, "I_RECMON"))
  log(string.format("Track %d: %s | ARM=%d | INPUT=%d | MON=%d | FX=%d", i + 1, name, arm, rin, rmon, reaper.TrackFX_GetCount(tr)))
end
if f then f:close() end
"""


def install_obs_config(obs_cfg, video_dir, camera_name=None, backup_dir=None,
                       dry_run=False, launch=False):
    """Write OBS profile + scene collection without touching any existing profiles."""
    cameras = hostenv.camera_devices()
    chosen = choose_camera(cameras, requested=camera_name,
                           preference=obs_cfg.get("camera_preference"))
    ini_text = build_obs_profile_ini(obs_cfg, video_dir)
    scene_doc = build_obs_scene_json(obs_cfg, chosen)
    scene_text = json.dumps(scene_doc, indent=4) + "\n"

    profile = obs_cfg.get("profile_name", "Acoustic-Vocal-Studio")
    collection = obs_cfg.get("collection_name", "Acoustic-Vocal-Studio")

    if backup_dir:
        bdir = Path(backup_dir)
        bdir.mkdir(parents=True, exist_ok=True)
        (bdir / "basic.ini").write_text(ini_text, encoding="utf-8")
        (bdir / f"{collection}.json").write_text(scene_text, encoding="utf-8")
        S.report(bdir / "basic.ini", "OBS profile copy")
        S.report(bdir / f"{collection}.json", "OBS scene collection copy")

    obs_root = hostenv.obs_config_dir()
    prof_path = obs_root / "basic/profiles" / profile / "basic.ini"
    scene_path = obs_root / "basic/scenes" / f"{collection}.json"

    if not dry_run:
        Path(video_dir).mkdir(parents=True, exist_ok=True)
        prof_path.parent.mkdir(parents=True, exist_ok=True)
        scene_path.parent.mkdir(parents=True, exist_ok=True)
        prof_path.write_text(ini_text, encoding="utf-8")
        scene_path.write_text(scene_text, encoding="utf-8")
        S.report(prof_path, f"installed OBS profile '{profile}'")
        S.report(scene_path, f"installed OBS scene '{collection}'")

        if launch:
            obs_bin = hostenv.find_app("obs")
            if not obs_bin:
                print(f"  {S.YELLOW}!{S.RESET} OBS Studio not found — install OBS to auto-launch",
                      file=sys.stderr)
            elif hostenv.IS_MAC:
                subprocess.Popen([
                    "open", "-a", "/Applications/OBS.app", "--args",
                    "--profile", profile, "--collection", collection,
                ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            else:
                subprocess.Popen([
                    str(obs_bin), "--profile", profile, "--collection", collection,
                ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    return {
        "profile": profile,
        "collection": collection,
        "camera": chosen,
        "video_dir": str(Path(video_dir).resolve()),
        "installed_profile": str(prof_path),
        "installed_scene": str(scene_path),
    }


def open_reaper_foreground(rpp_path):
    """Bring REAPER to the foreground with `rpp_path` loaded."""
    if hostenv.IS_MAC:
        subprocess.run(["open", "-a", "/Applications/REAPER.app", str(rpp_path)], check=False)
    else:
        binary = reaper_session.resolve_reaper_binary()
        if binary:
            subprocess.Popen([binary, str(rpp_path)],
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


def cmd_list(presets_doc):
    print(f"◈ Saved Studio Presets  {S.DIM}({PRESETS_PATH.relative_to(S.REPO_ROOT)}){S.RESET}")
    for key, cfg in presets_doc.get("presets", {}).items():
        print(f"\n  {S.BOLD}{key}{S.RESET}")
        print(f"    {cfg.get('description', '')}")
        r = cfg.get("reaper", {})
        if "guitar" in r:
            voicings = ", ".join(r["guitar"].get("voicings", {}).keys())
            print(f"    {S.DIM}REAPER: Line {r['guitar']['input_channel']} Guitar ({voicings}) + "
                  f"Line {r['vocals']['input_channel']} Vocals + Comfort Reverb | "
                  f"{r.get('sample_rate', S.RATE)} Hz 24-bit WAV{S.RESET}")
        elif "vocal_input_channel" in r:
            print(f"    {S.DIM}REAPER: YouTube 1080p MP4 + 24-bit WAV + OCR lyrics markers + "
                  f"Line {r['vocal_input_channel']} Vocals (fan gate) + {r.get('video_teleprompter_shortcut', 'Cmd+Shift+V')}{S.RESET}")
        obs = cfg.get("obs", {})
        if obs:
            print(f"    {S.DIM}OBS: profile '{obs.get('profile_name')}' / "
                  f"collection '{obs.get('collection_name')}'{S.RESET}")
    return 0


def cmd_acoustic_vocal(args, presets_doc):
    preset = presets_doc["presets"]["acoustic-vocal"]
    slug = slugify(args.name or f"acoustic-vocal-{dt.date.today().isoformat()}")
    session_dir = Path(args.out_dir or (Path("out") / slug))
    session_dir.mkdir(parents=True, exist_ok=True)
    (session_dir / "recordings").mkdir(parents=True, exist_ok=True)
    video_dir = session_dir / "video"
    video_dir.mkdir(parents=True, exist_ok=True)

    rpp_path = session_dir / f"{slug}.rpp"
    lua_path = session_dir / f"{slug}.setup.lua"
    report_path = session_dir / f"{slug}.setup-report.txt"
    plan_path = session_dir / f"{slug}.studio.json"

    rpp_text = build_acoustic_vocal_rpp(
        preset,
        guitar_input=args.guitar_input,
        vocal_input=args.vocal_input,
        guitar_style=args.guitar_style,
        tempo=args.tempo,
        monitoring=(args.monitoring == "on"),
        gate_enabled=not args.no_gate,
        title=args.name or slug,
    )
    lua_text = build_acoustic_vocal_lua(
        rpp_path, report_path, preset,
        guitar_input=args.guitar_input,
        vocal_input=args.vocal_input,
        guitar_style=args.guitar_style,
        monitoring=(args.monitoring == "on"),
        gate_enabled=not args.no_gate,
    )
    rpp_path.write_text(rpp_text, encoding="utf-8")
    lua_path.write_text(lua_text, encoding="utf-8")
    S.report(rpp_path, f"acoustic-vocal ({args.guitar_style}) .rpp")
    S.report(lua_path, "ReaScript live FX setup")

    obs_info = None
    if args.obs:
        obs_info = install_obs_config(
            preset["obs"], video_dir,
            camera_name=args.camera,
            backup_dir=session_dir / "obs",
            dry_run=args.dry_run,
            launch=args.open and not args.dry_run,
        )

    plan = {
        "preset": "acoustic-vocal",
        "slug": slug,
        "session_dir": str(session_dir.resolve()),
        "rpp": str(rpp_path.resolve()),
        "setup_lua": str(lua_path.resolve()),
        "guitar_input": args.guitar_input,
        "vocal_input": args.vocal_input,
        "guitar_style": args.guitar_style,
        "tempo": args.tempo,
        "monitoring": args.monitoring,
        "gate_enabled": not args.no_gate,
        "obs": obs_info,
    }
    plan_path.write_text(json.dumps(plan, indent=2) + "\n", encoding="utf-8")
    S.report(plan_path, "studio preset plan")

    if args.open and not args.dry_run:
        if reaper_session.apply_reascript_live(lua_path, report_path=report_path):
            S.report(report_path, "verified live REAPER state")
        open_reaper_foreground(rpp_path)
    return 0


def cmd_youtube_karaoke(args, presets_doc):
    preset = presets_doc["presets"]["youtube-karaoke"]
    obs_base = presets_doc["presets"]["acoustic-vocal"]["obs"]
    slug = slugify(args.name or f"karaoke-{dt.date.today().isoformat()}")
    session_dir = Path(args.out_dir or (Path("out") / slug))
    session_dir.mkdir(parents=True, exist_ok=True)
    (session_dir / "recordings").mkdir(parents=True, exist_ok=True)
    video_dir = session_dir / "video"
    video_dir.mkdir(parents=True, exist_ok=True)

    rpp_path = session_dir / f"{slug}.rpp"
    lua_path = session_dir / f"{slug}.karaoke-setup.lua"
    report_path = session_dir / f"{slug}.karaoke-setup-report.txt"
    plan_path = session_dir / f"{slug}.studio.json"

    karaoke_py = Path(__file__).resolve().parent / "karaoke.py"
    karaoke_cmd = [
        sys.executable, str(karaoke_py),
        "--youtube", args.url,
        "--ocr-lyrics", "--reaper", "--arm-mic",
        "--monitoring", args.monitoring,
        "--bpm", str(args.tempo),
        "-o", str(rpp_path),
    ]
    if args.semitones:
        karaoke_cmd += ["--semitones", str(args.semitones)]

    lua_text = build_karaoke_track_setup_lua(
        rpp_path, report_path, preset,
        vocal_input=args.vocal_input,
        monitoring=(args.monitoring == "on"),
        gate_enabled=not args.no_gate,
    )
    lua_path.write_text(lua_text, encoding="utf-8")

    obs_info = None
    if args.obs:
        obs_info = install_obs_config(
            obs_base, video_dir,
            camera_name=args.camera,
            backup_dir=session_dir / "obs",
            dry_run=args.dry_run,
            launch=args.open and not args.dry_run,
        )

    plan = {
        "preset": "youtube-karaoke",
        "slug": slug,
        "youtube_url": args.url,
        "session_dir": str(session_dir.resolve()),
        "rpp": str(rpp_path.resolve()),
        "karaoke_cmd": karaoke_cmd,
        "setup_lua": str(lua_path.resolve()),
        "vocal_input": args.vocal_input,
        "tempo": args.tempo,
        "semitones": args.semitones,
        "monitoring": args.monitoring,
        "gate_enabled": not args.no_gate,
        "teleprompter_shortcut": "Cmd+Shift+V",
        "obs": obs_info,
    }
    plan_path.write_text(json.dumps(plan, indent=2) + "\n", encoding="utf-8")
    S.report(plan_path, "YouTube karaoke studio plan")
    S.report(lua_path, f"vocal Line {args.vocal_input} + fan gate ReaScript")

    if args.dry_run:
        print(f"  {S.DIM}dry-run command: {' '.join(karaoke_cmd)}{S.RESET}")
        return 0

    S.run(karaoke_cmd)
    if args.open:
        if reaper_session.apply_reascript_live(lua_path, report_path=report_path):
            S.report(report_path, "verified live karaoke REAPER state")
        open_reaper_foreground(rpp_path)
    return 0


def cmd_produce_karaoke(args):
    session_dir = Path(args.session).expanduser()
    if not session_dir.is_dir():
        S.die(f"session directory not found: {session_dir}")

    rpp = next(iter(sorted(session_dir.glob("*.rpp"))), None)
    if not rpp:
        S.die(f"no .rpp project found in {session_dir}")
    backing = (next(iter(sorted(session_dir.glob("*.instrumental.wav"))), None)
               or next(iter(sorted(session_dir.glob("*backing*.wav"))), None))
    video = next(iter(sorted(session_dir.glob("*-video.mp4"))), None)
    lyrics = (next(iter(sorted(session_dir.glob("*.lyrics.md"))), None)
              or next(iter(sorted(session_dir.glob("lyrics.md"))), None))

    if args.vocal:
        vocal = Path(args.vocal).expanduser()
    else:
        rec_dir = session_dir / "recordings"
        takes = sorted(rec_dir.glob("*.wav"), key=lambda p: p.stat().st_mtime, reverse=True) if rec_dir.is_dir() else []
        if not takes:
            S.die(f"no recorded .wav takes found in {rec_dir} (pass --vocal FILE)")
        vocal = takes[0]

    tempo = args.tempo
    plan_file = session_dir / f"{rpp.stem}.studio.json"
    if tempo is None and plan_file.is_file():
        tempo = json.loads(plan_file.read_text(encoding="utf-8")).get("tempo", 98.0)
    tempo = float(tempo or 98.0)

    session_py = Path(__file__).resolve().parent / "session.py"
    cmd = [
        sys.executable, str(session_py),
        "-o", str(rpp),
        "--produce-vocal", str(vocal),
        "--tempo", str(tempo),
    ]
    if backing:
        cmd += ["--karaoke-backing", str(backing)]
    if video:
        cmd += ["--video", str(video)]
    if lyrics:
        cmd += ["--markers", str(lyrics)]
    if args.apply_live:
        cmd.append("--apply-live")
    if args.render:
        cmd += ["--render", str(args.render)]
    if args.open:
        cmd.append("--open")

    S.run(cmd)
    return 0


def cmd_setup_obs(args, presets_doc):
    obs_cfg = dict(presets_doc["presets"]["acoustic-vocal"]["obs"])
    if args.profile:
        obs_cfg["profile_name"] = args.profile
        obs_cfg["collection_name"] = args.profile
    video_dir = Path(args.video_dir or f"out/obs-{dt.date.today().isoformat()}/video")
    info = install_obs_config(
        obs_cfg, video_dir,
        camera_name=args.camera,
        backup_dir=video_dir.parent / "obs",
        dry_run=args.dry_run,
        launch=args.launch and not args.dry_run,
    )
    print(f"  {S.DIM}camera: {info['camera']['name']} | output: {info['video_dir']}{S.RESET}")
    return 0


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--list", action="store_true", help="list all saved studio presets")
    sub = ap.add_subparsers(dest="command")

    # 1. acoustic-vocal
    av = sub.add_parser("acoustic-vocal",
                        help="Acoustic Guitar (Line 1) + Vocals (Line 2) + Fan Gate + Nylon Voicing + OBS")
    av.add_argument("--name", "-n", help="session name/slug (default: acoustic-vocal-YYYY-MM-DD)")
    av.add_argument("--out-dir", "-o", help="override session folder (default: out/<slug>)")
    av.add_argument("--guitar-input", type=int, default=1, help="1-indexed interface input for guitar (default: 1)")
    av.add_argument("--vocal-input", type=int, default=2, help="1-indexed interface input for vocals (default: 2)")
    av.add_argument("--guitar-style", default="nylon", choices=["nylon", "steel"],
                    help="guitar monitoring tone voicing (default: nylon)")
    av.add_argument("--tempo", type=float, default=100.0, help="project tempo in BPM (default: 100)")
    av.add_argument("--monitoring", default="on", choices=["on", "off"], help="track input monitoring (default: on)")
    av.add_argument("--no-gate", action="store_true", help="leave ReaGate fan rejection bypassed")
    av.add_argument("--obs", action="store_true", help="also configure OBS Studio recording into <session>/video/")
    av.add_argument("--camera", help="camera name/UID for OBS (default: auto-detect OBSBOT Tiny 2)")
    av.add_argument("--open", action="store_true", help="apply FX live in REAPER and open REAPER (+ OBS if --obs)")
    av.add_argument("--dry-run", action="store_true", help="generate session files without touching live OBS/REAPER")

    # 2. youtube-karaoke
    yk = sub.add_parser("youtube-karaoke",
                        help="YouTube karaoke track + OCR lyric markers + Cmd+Shift+V video + Line 2 vocal mic")
    yk.add_argument("--url", "-u", required=True, help="YouTube karaoke video URL")
    yk.add_argument("--name", "-n", required=True, help="song name/slug (creates out/<slug>/)")
    yk.add_argument("--out-dir", "-o", help="override session folder (default: out/<slug>)")
    yk.add_argument("--vocal-input", type=int, default=2, help="1-indexed interface input for vocals (default: 2)")
    yk.add_argument("--tempo", type=float, default=98.0, help="song tempo in BPM (default: 98)")
    yk.add_argument("--semitones", type=float, default=0.0, help="optional key shift in semitones")
    yk.add_argument("--monitoring", default="on", choices=["on", "off"], help="vocal input monitoring (default: on)")
    yk.add_argument("--no-gate", action="store_true", help="leave vocal ReaGate fan rejection bypassed")
    yk.add_argument("--obs", action="store_true", help="also configure OBS Studio recording into <session>/video/")
    yk.add_argument("--camera", help="camera name/UID for OBS (default: auto-detect OBSBOT Tiny 2)")
    yk.add_argument("--open", action="store_true", help="apply Line 2 + fan gate live and open REAPER (+ OBS if --obs)")
    yk.add_argument("--dry-run", action="store_true", help="write studio plan & ReaScript without downloading/launching")

    # 3. produce-karaoke
    pk = sub.add_parser("produce-karaoke",
                        help="Produce & master the latest recorded vocal take from a karaoke session in REAPER")
    pk.add_argument("--session", "-s", required=True, help="path to existing karaoke session folder (e.g. out/my-song)")
    pk.add_argument("--vocal", help="specific vocal take WAV (default: newest WAV in <session>/recordings/)")
    pk.add_argument("--tempo", type=float, help="override BPM (default: read from <stem>.studio.json or 98)")
    pk.add_argument("--apply-live", action="store_true", help="apply FX live in REAPER and verify fx-report.txt")
    pk.add_argument("--render", help="also render the finished mix to this WAV path")
    pk.add_argument("--open", action="store_true", help="open the produced project in REAPER")

    # 4. setup-obs
    ob = sub.add_parser("setup-obs",
                        help="Install or update the Acoustic-Vocal-Studio OBS profile & scene collection")
    ob.add_argument("--video-dir", help="recording destination folder (default: out/obs-YYYY-MM-DD/video)")
    ob.add_argument("--profile", default="Acoustic-Vocal-Studio", help="OBS profile & scene collection name")
    ob.add_argument("--camera", help="camera name/UID (default: auto-detect OBSBOT Tiny 2)")
    ob.add_argument("--launch", action="store_true", help="launch OBS into this profile & scene collection")
    ob.add_argument("--dry-run", action="store_true", help="write local copies without modifying OBS config dir")

    args = ap.parse_args()
    presets_doc = load_presets()

    if args.list or not args.command:
        return cmd_list(presets_doc)
    if args.command == "acoustic-vocal":
        return cmd_acoustic_vocal(args, presets_doc)
    if args.command == "youtube-karaoke":
        return cmd_youtube_karaoke(args, presets_doc)
    if args.command == "produce-karaoke":
        return cmd_produce_karaoke(args)
    if args.command == "setup-obs":
        return cmd_setup_obs(args, presets_doc)
    ap.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
