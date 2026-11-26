import json
import tempfile
import unittest
import wave
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import desktop_audio as da
import desktop_detector as dd
import portable


def wav(path, samples=16000):
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1); w.setsampwidth(2); w.setframerate(16000)
        w.writeframes(b"\0\0" * samples)


class FakeModel:
    def __init__(self): self.calls = []
    def transcribe(self, path, **kw):
        self.calls.append((path, kw))
        text = "Local action item." if Path(path).stem == "me" else "Remote decision."
        return [SimpleNamespace(start=0.25, end=1.25, text=text)], SimpleNamespace(language="en")


class PortableTests(unittest.TestCase):
    def test_file_transcription(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "example.wav"
            wav(p)
            engine = FakeModel()
            result = portable.transcribe(p, "unused", engine=engine)
            self.assertIn("Remote decision.", result.read_text(encoding="utf-8"))
            self.assertIsNone(engine.calls[0][1]["language"])
            self.assertTrue(engine.calls[0][1]["vad_filter"])

    def test_dual_track_offsets(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            wav(root / "me.wav"); wav(root / "them.wav")
            (root / "session.json").write_text(json.dumps({"offsets":{"them": 2}}))
            engine = FakeModel()
            output = portable.transcribe(root,"unused",session=True,engine=engine)
            text = output.read_text(encoding="utf-8")
            self.assertIn("Local action item.", text)
            self.assertIn("Remote decision.", text)
            self.assertIn("[00:02]", text)
            self.assertIn("Remote speakers", text)
            self.assertEqual(len(engine.calls), 2)

    def test_empty_track_skipped(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            wav(root / "me.wav", 0); wav(root / "them.wav")
            self.assertEqual(len(portable.session_tracks(root)), 1)

    def test_model_files_required(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertFalse(portable.model_ready(d))
            for name in ("model.bin", "config.json", "tokenizer.json"):
                (Path(d) / name).write_bytes(b"fixture")
            self.assertTrue(portable.model_ready(d))

    def test_default_offline(self):
        with tempfile.TemporaryDirectory() as d:
            with self.assertRaises(RuntimeError):
                portable.load_model(d)


class CaptureTests(unittest.TestCase):
    def setUp(self):
        self.mic = da.Device("1","Mic")
        self.remote = da.Device("2","Monitor", loopback=True)

    def test_consent_required(self):
        with self.assertRaises(PermissionError):
            da.CaptureSession("/unused", self.mic, self.remote, consent=False)

    def test_windows_devices_must_be_loopback(self):
        with patch.object(da,"list_devices",return_value=([self.mic,self.remote],"1","2")):
            self.assertEqual(da.select_devices(system="Windows"), (self.mic,self.remote))
            self.assertEqual(da.select_devices(mic_only=True,system="Windows"), (self.mic,None))
            with self.assertRaises(RuntimeError):
                da.select_devices(output_id="1",system="Windows")

    def test_mac_system_input_explicit(self):
        with patch.object(da,"list_devices",return_value=([self.mic,self.remote],"1",None)):
            with self.assertRaises(RuntimeError):
                da.select_devices(system="Darwin")
            self.assertEqual(da.select_devices(output_id="2",system="Darwin"),(self.mic,self.remote))

    def test_linux_defaults_and_monitor(self):
        rows = [{"name":"mic","description":"Mic","monitor_of_sink_name":"n/a"},
                {"name":"sink.monitor","description":"Speakers","monitor_of_sink_name":"sink"}]
        with patch.object(da, "pactl", side_effect=[json.dumps(rows),"mic","sink"]):
            devices, mic, remote = da.linux_devices()
        self.assertFalse(devices[0].loopback)
        self.assertTrue(devices[1].loopback)
        self.assertEqual((mic,remote),("mic","sink.monitor"))

    def test_track_writes_valid_wav_and_stop_idempotent(self):
        import time
        with tempfile.TemporaryDirectory() as d:
            path = Path(d)/"track.wav"
            track = da.Track(path,self.mic,"Linux", time.monotonic())
            track.wav = wave.open(str(path),"wb")
            track.wav.setnchannels(1); track.wav.setsampwidth(2); track.wav.setframerate(16000)
            track._write(b"\0\0"*160)
            track.stop(); track.stop()
            with wave.open(str(path),"rb") as f:
                self.assertEqual(f.getnframes(),160)


class DetectionTests(unittest.TestCase):
    def test_linux_candidates_filter_corked_and_recorder(self):
        rows=[{"index":1,"corked":False,"properties":{"application.process.binary":"zoom","application.process.id":"10"}},
              {"index":2,"corked":True,"properties":{"application.process.binary":"chrome"}},
              {"index":3,"corked":False,"properties":{"application.process.binary":"parec"}},
              {"index":4,"corked":"no","properties":{"application.process.binary":"msedge"}}]
        self.assertEqual(dd.linux_candidates(rows),{"1:10":"Zoom","4:":"Edge"})

    def test_prompt_once_until_session_stops(self):
        d=dd.Detector(delay=12)
        self.assertIsNone(d.update({"a":"Zoom"},0))
        self.assertEqual(d.update({"a":"Zoom"},12),("a","Zoom"))
        self.assertIsNone(d.update({"a":"Zoom"},50))
        d.update({},51)
        d.update({"a":"Zoom"},52)
        self.assertEqual(d.update({"a":"Zoom"},64),("a","Zoom"))

if __name__ == "__main__":
    unittest.main()
