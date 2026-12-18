import contextlib
import io
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
import unittest
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1] / "skills" / "vidkit" / "scripts"
sys.path.insert(0, str(SCRIPTS))
import transcribe


class TranscribePrefixTest(unittest.TestCase):
    def test_dotted_prefix_uses_the_current_transcript(self):
        with TemporaryDirectory() as directory:
            folder = Path(directory)
            source = folder / "recording.wav"
            source.touch()
            prefix = folder / "talk.v2"
            stale = folder / "talk.srt"
            old = "1\n00:00:00,000 --> 00:00:01,000\nOld content\n\n"
            stale.write_text(old, encoding="utf-8")

            def fake_whisper(*_args, **_kwargs):
                Path(f"{prefix}.srt").write_text(
                    "1\n00:00:00,000 --> 00:00:01,000\nFresh transcript\n\n",
                    encoding="utf-8",
                )
                Path(f"{prefix}.txt").write_text("Fresh transcript", encoding="utf-8")
                Path(f"{prefix}.json").write_text("{}", encoding="utf-8")

            output = io.StringIO()
            with mock.patch.object(sys, "argv", ["transcribe.py", "-i", str(source), "-o", str(prefix)]), (
                mock.patch.multiple(
                    transcribe,
                    need=mock.Mock(return_value="whisper-cli"),
                    fetch_model=mock.Mock(return_value=Path("sample-model.bin")),
                    probe=mock.Mock(return_value={"has_audio": True, "duration": 2.0}),
                    extract_audio=mock.Mock(),
                    run=mock.Mock(side_effect=fake_whisper),
                )
            ), contextlib.redirect_stdout(output):
                transcribe.main()

            self.assertTrue(Path(f"{prefix}.vtt").is_file(), "dotted transcript prefix was lost")
            self.assertIn("Fresh transcript", Path(f"{prefix}.vtt").read_text(encoding="utf-8"))
            self.assertEqual(stale.read_text(encoding="utf-8"), old)
            self.assertIn("2 words", output.getvalue())
