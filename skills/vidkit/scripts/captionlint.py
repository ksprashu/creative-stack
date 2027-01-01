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

"""Caption readability checks and conservative SRT reflow. Times on disk are milliseconds."""

import math
import re
import textwrap


def limits(video, max_chars=None):
    """Allow old profiles and CLI overrides without mutating the brand."""
    rules = dict(maxCps=17, minDuration=1, maxLines=2, maxChars=42)
    custom = video.get("captions", {})
    if not isinstance(custom, dict):
        raise ValueError("video.captions must be an object")
    rules.update(custom)
    if max_chars is not None:
        rules["maxChars"] = max_chars
    for key in ("maxLines", "maxChars"):
        if type(rules[key]) is not int or rules[key] < 1:
            raise ValueError(f"video.captions.{key} must be a positive integer")
    for key in ("maxCps", "minDuration", "maxDuration"):
        if key not in rules:
            continue
        value = rules[key]
        if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
            raise ValueError(f"video.captions.{key} must be a positive number")
    if rules.get("maxDuration", math.inf) < rules["minDuration"]:
        raise ValueError("maxDuration must be at least minDuration")
    return rules


def _duration(cue):
    return round(1000 * cue["end"]) - round(1000 * cue["start"])


def _visible(text):
    return re.sub(r"</?[ibus]>", "", text, flags=re.I)


def lint(cues, rules):
    """Return (cue number, start time, findings), worst violations first."""
    errors = []
    latest = 0
    for index, cue in enumerate(cues, 1):
        lines = _visible(cue["text"]).splitlines() or [""]
        ms = _duration(cue)
        issues = []
        score = 0
        if round(cue["start"] * 1000) < latest:
            issues.append("overlap or out of order")
            score = math.inf
        latest = max(latest, round(cue["end"] * 1000))
        if ms <= 0:
            issues.append("non-positive duration")
            score = math.inf
        else:
            cps = len(" ".join(lines)) * 1000 / ms
            if cps > rules["maxCps"]:
                issues.append(f"{cps:.1f} CPS > {rules['maxCps']}")
                score = max(score, cps / rules["maxCps"])
            if ms / 1000 < rules["minDuration"]:
                issues.append(f"{ms / 1000:g}s < {rules['minDuration']}s")
                score = max(score, rules["minDuration"] * 1000 / ms)
            if ms / 1000 > rules.get("maxDuration", math.inf):
                issues.append(f"{ms / 1000:g}s > {rules['maxDuration']}s")
                score = max(score, ms / 1000 / rules["maxDuration"])
        for count, key, unit in ((len(lines), "maxLines", "lines"),
                                 (max(map(len, lines)), "maxChars", "chars on a line")):
            if count > rules[key]:
                issues.append(f"{count} {unit} > {rules[key]}")
                score = max(score, count / rules[key])
        if issues:
            errors.append((score, index, cue["start"], ", ".join(issues)))
    return [item[1:] for item in sorted(errors, key=lambda e: -e[0])]


def _split(cue, rules):
    """Wrap at words, then allocate minimum reading times plus any spare time."""
    # Keep intentional line breaks and never split an inline formatting span.
    if cue["text"] != _visible(cue["text"]) or not lint([cue], rules):
        return [cue]
    lines = textwrap.wrap(" ".join(cue["text"].split()), rules["maxChars"],
                          break_long_words=False, break_on_hyphens=False)
    n = rules["maxLines"]
    blocks = ["\n".join(lines[i:i + n]) for i in range(0, len(lines), n)]
    needed = [math.ceil(1000 * max(rules["minDuration"], len(s) / rules["maxCps"]))
              for s in blocks]
    spare = _duration(cue) - sum(needed)
    if not blocks or spare < 0 or any(len(line) > rules["maxChars"] for line in lines):
        return [cue]
    result = []
    extra, remainder = divmod(spare, len(blocks))
    start = round(cue["start"] * 1000)
    for i, (block, minimum) in enumerate(zip(blocks, needed)):
        end = start + minimum + extra + (1 if i < remainder else 0)
        result.append(dict(start=start / 1000, end=end / 1000, text=block))
        start = end
    return result


def reflow(cues, rules):
    """Pool adjacent cues only when a short or fast cue needs more reading time."""
    def rushed(cue):
        seconds = _duration(cue) / 1000
        return seconds < rules["minDuration"] or len(_visible(cue["text"])) > seconds * rules["maxCps"]

    capacity = rules["maxLines"] * (rules["maxChars"] + 1) - 1
    groups = []
    for cue in cues:
        groups.append(cue.copy())
        while len(groups) > 1:
            left, right = groups[-2:]
            gap = round(right["start"] * 1000) - round(left["end"] * 1000)
            if not 0 <= gap <= 250 or min(_duration(left), _duration(right)) <= 0:
                break
            # Never pull a long run of rushed speech into a single caption.
            if len(left["text"]) + len(right["text"]) + 1 > capacity:
                break
            if not (rushed(left) or rushed(right)):
                break
            groups[-2:] = [dict(start=left["start"], end=right["end"],
                                text=left["text"] + " " + right["text"])]
    return [part for cue in groups for part in _split(cue, rules)]
