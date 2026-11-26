#!/usr/bin/env python3
"""Лимит RIFF WAV: tap-поток не должен умирать на struct.error при close()."""
import os
import struct
import sys
import tempfile
import unittest
import wave

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

import record  # noqa: E402


class _Sink:
    def __init__(self):
        self.data = b""

    def writeframes(self, chunk):
        self.data += chunk


class WavLimitTests(unittest.TestCase):
    def test_chunk_clipped_to_riff_max(self):
        s = _Sink()
        n, full = record.wav_write_chunk(s, b"\x00" * 100, record.WAV_MAX_DATA - 10)
        self.assertTrue(full)
        self.assertEqual(n, 10)
        self.assertEqual(len(s.data), 10)

    def test_already_full_writes_nothing(self):
        s = _Sink()
        n, full = record.wav_write_chunk(s, b"\x00" * 16, record.WAV_MAX_DATA)
        self.assertTrue(full)
        self.assertEqual(n, 0)
        self.assertEqual(s.data, b"")

    def test_odd_room_does_not_split_sample(self):
        s = _Sink()
        n, full = record.wav_write_chunk(
            s, b"\x00" * 16, record.WAV_MAX_DATA - 3, sample_bytes=2)
        self.assertTrue(full)
        self.assertEqual(n, 2)
        self.assertEqual(len(s.data), 2)

    def test_stdlib_close_raises_past_4gib(self):
        """То же struct.error, что у Thread-8 в meeting-watch 2026-09-09."""
        fd, path = tempfile.mkstemp(suffix=".wav")
        os.close(fd)
        wf = wave.open(path, "wb")
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(8000)
        wf.writeframes(b"\x00\x00")
        wf._datawritten = 4294967296
        with self.assertRaises(struct.error) as ctx:
            wf.close()
        self.assertIn("4294967295", str(ctx.exception))
        os.remove(path)

    def test_close_wav_swallows_overflow(self):
        fd, path = tempfile.mkstemp(suffix=".wav")
        os.close(fd)
        wf = wave.open(path, "wb")
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(8000)
        wf.writeframes(b"\x00\x00")
        wf._datawritten = 4294967296
        record.close_wav(wf)
        os.remove(path)

    def test_real_wave_close_ok_when_clipped(self):
        fd, path = tempfile.mkstemp(suffix=".wav")
        os.close(fd)
        try:
            wf = wave.open(path, "wb")
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(8000)
            n, full = record.wav_write_chunk(
                wf, b"\x00" * 1000, 0, max_data=100)
            self.assertTrue(full)
            self.assertEqual(n, 100)
            record.close_wav(wf)
            with wave.open(path, "rb") as r:
                self.assertEqual(r.getnframes() * r.getsampwidth(), 100)
        finally:
            os.remove(path)


if __name__ == "__main__":
    unittest.main()
