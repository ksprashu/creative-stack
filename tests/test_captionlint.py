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

import contextlib
import io
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "skills/vidkit/scripts"))
import captionlint  # noqa: E402
import captions  # noqa: E402
from vidlib import parse_srt, write_srt  # noqa: E402


def cue(start, end, text):
    return dict(start=start, end=end, text=text)


class CaptionTests(unittest.TestCase):
    def setUp(self):
        self.rules = captionlint.limits({})
        self.cut = [cue(0, 0.2, "Quick edit."), cue(0.2, 3, "Then a pause.")]

    def test_rushed_cut_and_repair(self):
        errors = captionlint.lint(self.cut, self.rules)
        self.assertEqual(len(errors), 1)
        self.assertIn("55.0 CPS", errors[0][2])
        self.assertIn("0.2s", errors[0][2])
        fixed = captionlint.reflow(self.cut, self.rules)
        self.assertEqual(fixed, [cue(0, 3, "Quick edit. Then a pause.")])
        self.assertFalse(captionlint.lint(fixed, self.rules))
        self.assertEqual(self.cut[0]["end"], 0.2)

    def test_word_boundaries_and_millisecond_round_trip(self):
        rules = captionlint.limits({"captions": {"maxChars": 5, "maxLines": 1}})
        fixed = captionlint.reflow([cue(1, 4.003, "one two three")], rules)
        self.assertEqual([c["text"] for c in fixed], ["one", "two", "three"])
        self.assertEqual((fixed[0]["start"], fixed[-1]["end"]), (1, 4.003))
        self.assertEqual([c["end"] for c in fixed[:-1]], [c["start"] for c in fixed[1:]])
        self.assertFalse(captionlint.lint(fixed, rules))

    def test_long_gap_overlap_and_no_spare_time(self):
        for cues in ([cue(0, 0.2, "Wait"), cue(2, 4, "Here")],
                     [cue(0, 2, "One"), cue(1, 3, "Two")],
                     [cue(1, 1, "Zero")], [cue(2, 1, "Backwards")],
                     [cue(0, 1, "x" * 90)], [cue(0, 0.2, "<i>No</i>")]):
            self.assertEqual(captionlint.reflow(cues, self.rules), cues)
            self.assertTrue(captionlint.lint(cues, self.rules))

    def test_brand_limits_and_exact_thresholds(self):
        video = {"captions": {"maxChars": 2, "maxLines": 1, "maxCps": 4,
                              "minDuration": 0.75, "maxDuration": 2}}
        rules = captionlint.limits(video, 3)
        self.assertFalse(captionlint.lint([cue(0.1, 0.85, "<i>hey</i>")], rules))
        for sample in (cue(0, 1, "four"), cue(0, 1, "x\ny"), cue(0, 3, "ok")):
            self.assertTrue(captionlint.lint([sample], rules))
        self.assertEqual(video["captions"]["maxChars"], 2)
        with self.assertRaises(ValueError):
            captionlint.limits(video, 0)

    def test_nested_overlap_and_worst_first(self):
        problems = captionlint.lint([cue(0, 5, "a\nb\nc"), cue(1, 2, "ok"),
                                       cue(3, 4, "ok")], self.rules)
        self.assertEqual([p[0] for p in problems], [2, 3, 1])
        self.assertIn("overlap", problems[1][2])

    def test_report_limits_burn_warnings_but_not_lint(self):
        errors = io.StringIO()
        cues = [cue(n, n + 0.5, "hi") for n in range(6)] + [cue(6, 6.01, "urgent")]
        with contextlib.redirect_stderr(errors):
            self.assertTrue(captions.report(cues, self.rules, limit=5))
        self.assertTrue(errors.getvalue().startswith("cue 7 at 00:00:06.000"))
        self.assertIn("2 more cues", errors.getvalue())
        self.assertEqual(len(captionlint.lint(cues, self.rules)), 7)

    def test_keep_manual_line_breaks_and_unbreakable_words(self):
        cues = [cue(0, 3, "One speaker.\nAnother."), cue(3, 10, "w" * 50)]
        self.assertEqual(captionlint.reflow(cues, self.rules), cues)
        self.assertIn("50 chars", captionlint.lint(cues, self.rules)[0][2])

    def test_lint_and_reflow_cli(self):
        with tempfile.TemporaryDirectory() as folder:
            src, dst = Path(folder) / "cut.srt", Path(folder) / "out.srt"
            write_srt(src, self.cut)
            original = src.read_bytes()

            def run(*args):
                with patch.object(sys, "argv", ["captions.py", "-s", str(src), *args]):
                    return captions.main()

            errors = io.StringIO()
            with contextlib.redirect_stderr(errors):
                self.assertEqual(run("--lint", "-o", str(dst)), 1)
                self.assertFalse(dst.exists())
                self.assertIn("00:00:00.000", errors.getvalue())
                with self.assertRaises(SystemExit):
                    run("--reflow", "-o", str(src))
                self.assertEqual(run("--reflow", "-o", str(dst)), 0)
                self.assertEqual(src.read_bytes(), original)
                self.assertFalse(captionlint.lint(parse_srt(dst), self.rules))
                with patch.object(captions, "tokens", return_value={"video": {"captions": {
                        "maxCps": 56, "minDuration": 0.2}}}):
                    self.assertEqual(run("--lint"), 0)
