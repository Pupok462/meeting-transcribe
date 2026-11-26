#!/usr/bin/env python3
"""compress.py: WAV расшифрованных сессий → m4a, без потери записи."""
import os
import subprocess
import sys
import tempfile
import time
import unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

import compress  # noqa: E402


def make_wav(path, seconds=3, rate=16000):
    subprocess.run(
        [compress._bin("ffmpeg"), "-y", "-v", "error", "-f", "lavfi",
         "-i", f"sine=frequency=440:duration={seconds}:sample_rate={rate}",
         "-ac", "1", "-c:a", "pcm_s16le", path],
        check=True)
    old = time.time() - 3600
    os.utime(path, (old, old))


class CompressTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        self.s = os.path.join(self.root, "2026-11-05-1200-test")
        os.makedirs(self.s)
        make_wav(os.path.join(self.s, "me.wav"))
        make_wav(os.path.join(self.s, "them.wav"), seconds=4, rate=24000)
        self.quiet = lambda *_: None

    def tearDown(self):
        self.tmp.cleanup()

    def files(self):
        return sorted(os.listdir(self.s))

    def test_without_transcript_untouched(self):
        self.assertEqual(compress.sweep(self.root, log=self.quiet), (0, 0, 0))
        self.assertEqual(self.files(), ["me.wav", "them.wav"])

    def test_transcribed_session_compressed(self):
        open(os.path.join(self.s, "x.transcript.md"), "w").close()
        wav_dur = compress.duration(os.path.join(self.s, "them.wav"))
        s, f, freed = compress.sweep(self.root, log=self.quiet)
        self.assertEqual((s, f), (1, 2))
        self.assertGreater(freed, 0)
        self.assertEqual(self.files(), ["me.m4a", "them.m4a", "x.transcript.md"])
        self.assertAlmostEqual(
            compress.duration(os.path.join(self.s, "them.m4a")), wav_dur, delta=0.2)
        # повторный проход ничего не делает
        self.assertEqual(compress.sweep(self.root, log=self.quiet), (0, 0, 0))

    def test_transcribing_lock_skips(self):
        open(os.path.join(self.s, "x.transcript.md"), "w").close()
        open(os.path.join(self.s, ".transcribing"), "w").close()
        self.assertEqual(compress.sweep(self.root, log=self.quiet), (0, 0, 0))
        self.assertIn("me.wav", self.files())

    def test_fresh_wav_skipped(self):
        open(os.path.join(self.s, "x.transcript.md"), "w").close()
        os.utime(os.path.join(self.s, "me.wav"), None)  # только что писался
        self.assertEqual(compress.sweep(self.root, log=self.quiet), (0, 0, 0))
        self.assertEqual(compress.compress_session(self.s, log=self.quiet)[0], 2)

    def test_mismatched_existing_m4a_keeps_wav(self):
        open(os.path.join(self.s, "x.transcript.md"), "w").close()
        other = os.path.join(self.root, "short.wav")
        make_wav(other, seconds=1)
        subprocess.run([compress._bin("ffmpeg"), "-y", "-v", "error", "-i", other,
                        "-c:a", "aac", os.path.join(self.s, "me.m4a")], check=True)
        errors = []
        compress.sweep(self.root, log=errors.append)
        self.assertIn("me.wav", self.files())
        self.assertNotIn("them.wav", self.files())
        self.assertEqual(len(errors), 1)

    def test_dry_run_changes_nothing(self):
        open(os.path.join(self.s, "x.transcript.md"), "w").close()
        s, f, b = compress.sweep(self.root, dry_run=True, log=self.quiet)
        self.assertEqual((s, f), (1, 2))
        self.assertIn("me.wav", self.files())


if __name__ == "__main__":
    unittest.main()
