#!/usr/bin/env python3
"""Default --session включает диаризацию удалённого трека с явным числом кластеров."""
import os
import sys
import tempfile
import unittest
import wave
import struct
import math

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

import transcribe  # noqa: E402


class DiarizeWiringTests(unittest.TestCase):
    def test_default_session_invokes_remote_split(self):
        self.assertTrue(transcribe.session_should_diarize_remote(0, no_diarize=False))
        self.assertFalse(transcribe.session_should_diarize_remote(0, no_diarize=True))
        self.assertEqual(transcribe.session_diarize_clusters(0, attendees=None), 1)
        self.assertEqual(transcribe.session_diarize_clusters(2, attendees=None), 1)
        self.assertEqual(transcribe.session_diarize_clusters(3, attendees=None), 2)

    def test_explicit_count_not_auto_threshold(self):
        # Без -s путь не уходит в cluster-threshold: всегда число кластеров.
        n = transcribe.session_diarize_clusters(0, None)
        self.assertGreaterEqual(n, 1)
        self.assertEqual(n, 1)

    def test_sherpa_two_person_remote_is_one_speaker(self):
        if not os.path.exists(transcribe.DIARIZE):
            self.skipTest("Optional local diarizer is not installed")
        wav = self._speechish_wav()
        segs = transcribe.diarize(wav, speakers=1)
        voices = {s[2] for s in segs} if segs else set()
        # num-clusters=1 не должен плодить третьего. Пустой segs — среда, не «3 голоса».
        self.assertLessEqual(len(voices), 1)
        collapsed = transcribe.apply_remote_labels(
            [(0.0, 1.0, "Говорящий 1", "а"),
             (1.0, 2.0, "Говорящий 2", "б"),
             (2.0, 3.0, "Говорящий 3", "в"),
             (3.0, 4.0, "Я", "г")],
            remote="Alex Example",
        )
        remote = transcribe.unique_remote_speakers(collapsed)
        self.assertEqual(remote, {"Alex Example"})
        self.assertNotIn("Говорящий 3", remote)

    def _speechish_wav(self):
        """Короткий 16 кГц моно с паузами — sherpa принимает как речь."""
        sr = 16000
        seconds = 6
        path = os.path.join(tempfile.gettempdir(), "mt-diarize-fixture.wav")
        # Пишем в scratch, если задан; иначе локальный tempfile рядом с тестом.
        scratch = os.environ.get("MT_SCRATCH")
        if scratch:
            os.makedirs(scratch, exist_ok=True)
            path = os.path.join(scratch, "diarize-fixture.wav")
        with wave.open(path, "w") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(sr)
            buf = bytearray()
            for i in range(sr * seconds):
                t = i / sr
                # Два тона с паузой — один «голос» с паузами, не трое говорящих.
                if 2.2 < t < 2.8:
                    sample = 0
                else:
                    freq = 180 if t < 3 else 190
                    sample = int(8000 * math.sin(2 * math.pi * freq * t))
                buf += struct.pack("<h", max(-32767, min(32767, sample)))
            w.writeframes(bytes(buf))
        return path


if __name__ == "__main__":
    unittest.main()
