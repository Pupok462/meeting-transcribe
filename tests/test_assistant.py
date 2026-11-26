"""No live microphone, dialogs, or Terminal launches in these tests."""
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import assistant
import record


class DetectorTests(unittest.TestCase):
    def test_only_known_apps_and_debounce(self):
        d = assistant.Detector(debounce=12)
        d.event("MIC_START 10", 0, resolve=lambda _: "/Applications/OpenWhispr.app")
        d.event("MIC_START 11", 0, resolve=lambda _: "/usr/bin/ffmpeg")
        d.event("MIC_START 12", 0, resolve=lambda _: "/Applications/zoom.us.app/zoom.us")
        self.assertIsNone(d.next_prompt(11.99))
        candidate = d.next_prompt(12)
        self.assertEqual(candidate.app, "Zoom")
        self.assertIsNone(d.next_prompt(100))

    def test_stopped_candidate_is_not_valid(self):
        d = assistant.Detector(debounce=0)
        d.event("MIC_START 20", 0, resolve=lambda _: "Google Chrome Helper")
        a = d.next_prompt(0)
        d.event("MIC_STOP 20", 1)
        d.event("MIC_START 20", 2, resolve=lambda _: "Google Chrome Helper")
        b = d.next_prompt(2)
        self.assertFalse(d.current(a))
        self.assertTrue(d.current(b))

    def test_duplicate_event_does_not_reprompt(self):
        d = assistant.Detector(debounce=0)
        d.event("MIC_START 10", 0, resolve=lambda _: "Microsoft Teams")
        self.assertIsNotNone(d.next_prompt(0))
        d.event("MIC_START 10", 1, resolve=lambda _: "Microsoft Teams")
        self.assertIsNone(d.next_prompt(100))

    def test_reject_unrecognized_event(self):
        d = assistant.Detector()
        for line in ("MIC_START -1", "MIC_START 0", "MIC_START 1", "MIC_START nope", "garbage"):
            d.event(line, 0, resolve=lambda _: "zoom")
        self.assertFalse(d.active)


class ConsentTests(unittest.TestCase):
    def candidate(self):
        return assistant.Candidate(123, "Zoom", 1, 0)

    def test_explicit_affirmative_dialog_only(self):
        for reply, accepted in (("Record\n", True), ("Skip\n", False), ("", False)):
            with patch.object(assistant.subprocess, "run") as run:
                run.return_value.returncode = 0
                run.return_value.stdout = reply
                self.assertEqual(assistant.prompt(self.candidate()), accepted)

    def test_failed_dialog_does_not_record(self):
        with patch.object(assistant.subprocess, "run", side_effect=OSError("no UI")):
            self.assertFalse(assistant.prompt(self.candidate()))

    def test_visible_console_and_lease(self):
        with tempfile.TemporaryDirectory() as d, patch.object(assistant.subprocess, "run") as run:
            path, launcher = assistant.launch_console(Path(d), self.candidate(), "auto",
                                                      "ggml-large-v3-turbo.bin", 100)
            self.assertEqual(json.loads(path.read_text())["expires"], 115)
            self.assertIn("--consent", launcher.read_text())
            self.assertIn("--meeting-lease", launcher.read_text())
            self.assertIn("MT_RUN_DIR", launcher.read_text())
            self.assertEqual(run.call_args[0][0][:3], ["/usr/bin/open", "-a", "Terminal"])
            with patch.dict(os.environ, {"MT_RUN_DIR": d}):
                self.assertTrue(record.meeting_lease_valid(path, now=101))
                self.assertFalse(record.meeting_lease_valid(path, now=115))
                path.with_suffix(".done").touch()
                self.assertFalse(record.meeting_lease_valid(path, now=101))

    def test_lease_fail_closed(self):
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {"MT_RUN_DIR": d}):
            p = Path(d) / ("a" * 32 + ".json")
            self.assertFalse(record.meeting_lease_valid(p, now=100))
            p.write_text("broken")
            self.assertFalse(record.meeting_lease_valid(p, now=100))
            p.write_text('{"expires": 999999}')
            self.assertFalse(record.meeting_lease_valid(p, now=100))
            unrelated = Path(d) / "other.json"
            unrelated.write_text('{"expires": 110}')
            self.assertFalse(record.meeting_lease_valid(unrelated, now=100))


if __name__ == "__main__":
    unittest.main()
