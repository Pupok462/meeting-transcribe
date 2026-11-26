"""Regression tests for sanitized defaults and privacy boundaries."""
import os
import tempfile
import wave
import unittest
from pathlib import Path
from unittest.mock import patch

import pipeline
import record
import transcribe


class PublicDefaultsTests(unittest.TestCase):
    def test_no_automatic_recording(self):
        with patch("sys.argv", ["record.py", "test"]), patch.object(record, "find_mic") as find:
            with self.assertRaises(SystemExit):
                record.main()
            find.assert_not_called()

    def test_dictionary_is_explicit(self):
        with patch.dict(os.environ, {}, clear=True), patch.object(transcribe, "USE_APPDB", False), patch("sqlite3.connect") as connect:
            self.assertEqual(transcribe.dictionary(), "")
            connect.assert_not_called()

    def test_dictionary_path(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "vocab.txt"
            p.write_text("PostgreSQL\nExampleTerm\n")
            with patch.dict(os.environ, {"MT_DICTIONARY_FILE": str(p)}):
                self.assertEqual(transcribe.dictionary(), "PostgreSQL, ExampleTerm")

    def test_notice_preserved(self):
        self.assertFalse(pipeline.is_hallucination("This meeting is being recorded"))

    def test_attendee_filtering(self):
        self.assertEqual(pipeline.counterpart_name("Zoom Meeting", [
            {"displayName": "Sam Example", "self": True},
            {"displayName": "Alex Example"},
        ]), "Alex Example")

    def test_echo_and_turns(self):
        lines = [(10.0, 12.0, "Собеседник", "the integration tests are ready"),
                 (10.1, 12.0, pipeline.LOCAL_LABEL, "the integration tests are ready"),
                 (14.0, 15.0, pipeline.LOCAL_LABEL, "great, thank you")]
        result, count = pipeline.strip_leak(lines)
        self.assertGreaterEqual(count, 1)
        self.assertIn("great, thank you", [row[3] for row in result])

    def test_file_to_markdown_without_external_integrations(self):
        with tempfile.TemporaryDirectory() as d:
            audio = Path(d) / "example.wav"
            with wave.open(str(audio), "wb") as f:
                f.setnchannels(1)
                f.setsampwidth(2)
                f.setframerate(16000)
                f.writeframes(b"\0\0" * 32000)
            fake_result = {"segments": [{"start": 0.0, "end": 1.5,
                                         "text": "The test is complete."}]}
            with patch("sys.argv", ["transcribe.py", str(audio), "-l", "en", "--no-diarize"]), \
                 patch.object(transcribe, "WhisperServer") as whisper, \
                 patch.object(transcribe, "ask_bridge") as notes, \
                 patch.object(transcribe, "publish_openwhispr") as publish:
                whisper.return_value.transcribe.return_value = fake_result
                self.assertEqual(transcribe.main(), 0)
                notes.assert_not_called()
                publish.assert_not_called()
            text = audio.with_name("example.transcript.md").read_text()
            self.assertIn("[00:00] The test is complete.", text)

    def test_notes_require_model(self):
        with patch("sys.argv", ["transcribe.py", "nonexistent.wav", "--notes"]), patch.dict(os.environ, {}, clear=True):
            with self.assertRaises(SystemExit) as error:
                transcribe.main()
        self.assertEqual(error.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
