"""Visible, explicit-consent dual-track audio capture on desktop operating systems."""
from __future__ import annotations

import datetime
import json
import os
import platform
import re
import shutil
import subprocess
import threading
import time
import wave
import uuid
from dataclasses import dataclass
from pathlib import Path

from portable import atomic_text


@dataclass(frozen=True)
class Device:
    id: str
    name: str
    rate: int = 16000
    channels: int = 1
    loopback: bool = False


def platform_name():
    return platform.system()


def pactl(*args):
    return subprocess.check_output(["pactl", *args], text=True, timeout=5).strip()


def linux_devices():
    sources = pactl("-f", "json", "list", "sources")
    records = json.loads(sources)
    default_mic = pactl("get-default-source")
    default_sink = pactl("get-default-sink")
    devices = [Device(str(x["name"]), x.get("description", x["name"]),
                      loopback=(str(x.get("monitor_of_sink_name", "")).lower() not in ("", "n/a", "none") or x["name"].endswith(".monitor")))
               for x in records]
    return devices, default_mic, default_sink + ".monitor"


def windows_devices():
    import pyaudiowpatch as pa
    with pa.PyAudio() as p:
        api = p.get_host_api_info_by_type(pa.paWASAPI)
        devices = []
        for i in range(p.get_device_count()):
            d = p.get_device_info_by_index(i)
            if d.get("hostApi") != api["index"] or d["maxInputChannels"] < 1:
                continue
            devices.append(Device(str(i), d["name"], int(d["defaultSampleRate"]),
                                  int(d["maxInputChannels"]), bool(d.get("isLoopbackDevice"))))
        try:
            loop = str(p.get_default_wasapi_loopback()["index"])
        except (OSError, LookupError):
            loop = None
        return devices, str(api["defaultInputDevice"]), loop


def mac_devices():
    import sounddevice as sd
    devices = [Device(str(i), d["name"], int(d["default_samplerate"]),
                      int(d["max_input_channels"]), False)
               for i, d in enumerate(sd.query_devices()) if d["max_input_channels"] > 0]
    idx = int(sd.default.device[0])
    return devices, str(idx), None


def list_devices(system=None):
    system = system or platform_name()
    if system == "Windows":
        return windows_devices()
    if system == "Linux":
        if not shutil.which("pactl") or not shutil.which("parec"):
            raise RuntimeError("Install PulseAudio utilities and use a running PulseAudio/PipeWire-Pulse session.")
        return linux_devices()
    if system == "Darwin":
        return mac_devices()
    raise RuntimeError("Desktop capture supports Windows, Linux and macOS.")


def select_devices(mic_id=None, output_id=None, mic_only=False, system=None):
    system = system or platform_name()
    devices, mic_default, remote_default = list_devices(system)
    lookup = {d.id: d for d in devices}
    mic = lookup.get(str(mic_id if mic_id is not None else mic_default))
    if mic is None or mic.loopback:
        raise RuntimeError("Select an available non-loopback microphone.")
    if mic_only:
        return mic, None
    remote = lookup.get(str(output_id if output_id is not None else remote_default))
    if remote is None:
        if system == "Darwin":
            raise RuntimeError("Select an already configured virtual system-audio input, or choose microphone only.")
        raise RuntimeError("Default system-audio monitor is unavailable. Select an output loopback or use microphone only.")
    if remote.id == mic.id:
        raise RuntimeError("Microphone and system-audio devices must be different.")
    if system in ("Windows", "Linux") and not remote.loopback:
        raise RuntimeError("System-audio track must be a loopback/monitor device.")
    return mic, remote


class Track:
    """Bounded WAV writing; callbacks never control permission or start capture."""
    def __init__(self, path, device, system, begin):
        self.path, self.device, self.system, self.begin = path, device, system, begin
        self.wav = None
        self.stream = None
        self.owner = None
        self.process = None
        self.worker = None
        self.error = None
        self.offset = None
        self.frames = 0
        self.closed = False
        self.lock = threading.Lock()
        self.stop_event = threading.Event()

    def _write(self, data):
        # Capture all channels, store mono PCM. Never open a single-channel WASAPI
        # loopback on a multi-channel device.
        with self.lock:
            if self.closed or not self.wav or not data:
                return
            try:
                width = self.device.channels * 2
                frames = len(data) // width
                if not frames:
                    return
                now = time.monotonic() - self.begin
                if self.offset is None:
                    self.offset = max(0.0, now - frames / self.device.rate)
                # Loopback devices may provide no packets during silence. Preserve
                # approximate wall-clock alignment instead of compressing the gap.
                missing = int((now - self.offset) * self.device.rate) - self.frames - frames
                if missing > self.device.rate // 2:
                    if missing > self.device.rate * 30:
                        self.error = "Long audio discontinuity; timestamps may drift."
                    missing = min(missing, self.device.rate * 30, max(0, self.device.rate * 7200 - self.frames))
                    while missing:
                        count = min(missing, self.device.rate)
                        self.wav.writeframesraw(b"\0\0" * count)
                        self.frames += count
                        missing -= count
                frames = min(frames, max(0, self.device.rate * 7200 - self.frames))
                if self.device.channels > 1:
                    import numpy as np
                    pcm = np.frombuffer(data[:frames * width], dtype="<i2").reshape(-1, self.device.channels)
                    mono = pcm.mean(axis=1).astype("<i2").tobytes()
                else:
                    mono = data[:frames*2]
                self.wav.writeframesraw(mono)
                self.frames += frames
            except Exception as exc:
                self.error = str(exc)

    def start(self):
        self.wav = wave.open(str(self.path), "wb")
        self.wav.setnchannels(1)
        self.wav.setsampwidth(2)
        self.wav.setframerate(self.device.rate)
        try:
            if self.system == "Windows":
                import pyaudiowpatch as pa
                self.owner = pa.PyAudio()
                def callback(data, frame_count, time_info, status):
                    if self.stop_event.is_set():
                        return None, pa.paComplete
                    self._write(data)
                    return None, pa.paContinue
                self.stream = self.owner.open(format=pa.paInt16, channels=self.device.channels,
                    rate=self.device.rate, input=True, input_device_index=int(self.device.id),
                    frames_per_buffer=1024, stream_callback=callback, start=False)
                self.stream.start_stream()
            elif self.system == "Linux":
                self.process = subprocess.Popen(["parec", "--raw", "--format=s16le",
                    f"--rate={self.device.rate}", f"--channels={self.device.channels}",
                    f"--device={self.device.id}"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
                def drain():
                    try:
                        while not self.stop_event.is_set():
                            data = self.process.stdout.read(4096)
                            if not data:
                                break
                            self._write(data)
                        if not self.stop_event.is_set():
                            self.error = "Audio input ended unexpectedly."
                    except Exception as exc:
                        self.error = str(exc)
                self.worker = threading.Thread(target=drain, daemon=True)
                self.worker.start()
            else:
                import sounddevice as sd
                def callback(data, frames, time_info, status):
                    if not self.stop_event.is_set():
                        self._write(bytes(data))
                self.stream = sd.RawInputStream(device=int(self.device.id), samplerate=self.device.rate,
                    channels=self.device.channels, dtype="int16", blocksize=1024, callback=callback)
                self.stream.start()
        except BaseException:
            self.stop()
            raise

    def stop(self):
        self.stop_event.set()
        if self.closed:
            return
        try:
            if self.process:
                if self.process.poll() is None:
                    self.process.terminate()
                    try:
                        self.process.wait(timeout=4)
                    except subprocess.TimeoutExpired:
                        self.process.kill()
                        self.process.wait(timeout=4)
                if self.worker:
                    self.worker.join(5)
                if self.process.stdout:
                    self.process.stdout.close()
                self.process = None
            if self.stream:
                try:
                    self.stream.stop_stream() if self.system == "Windows" else self.stream.stop()
                finally:
                    self.stream.close()
                    self.stream = None
        finally:
            try:
                if self.owner:
                    self.owner.terminate()
                    self.owner = None
            finally:
                with self.lock:
                    self.closed = True
                    if self.wav:
                        self.wav.close()
                        self.wav = None


class CaptureSession:
    def __init__(self, root, mic, remote, consent=False, system=None, room_id=None):
        if consent is not True:
            raise PermissionError("Obtain all participants' consent before recording.")
        if room_id is not None and not re.fullmatch(r"[0-9a-f]{32}",room_id):
            raise ValueError("Use the exact 32-character meeting room ID.")
        self.room_id = room_id
        self.root, self.mic, self.remote = Path(root), mic, remote
        self.system = system or platform_name()
        self.tracks = []
        self.started_at = None
        self.started_utc = None
        self.capture_id = uuid.uuid4().hex
        self.path = None

    def start(self, name="Meeting"):
        if self.path is not None:
            raise RuntimeError("Capture already started.")
        name = re.sub(r"[^\w-]+", "-", name.strip()).strip("-")[:40] or "meeting"
        self.path = self.root / (datetime.datetime.now().strftime("%Y-%m-%d-%H%M%S-%f") + "-" + name)
        self.path.mkdir(parents=True, exist_ok=False, mode=0o700)
        self.started_at = time.monotonic()
        self.started_utc = datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="milliseconds")
        for stem, device in (("me", self.mic), ("them", self.remote)):
            if device is None:
                continue
            track = Track(self.path / f"{stem}.wav", device, self.system, self.started_at)
            self.tracks.append((stem, track))
            try:
                track.start()
            except BaseException:
                self.stop()
                raise
        return self.path

    def stop(self):
        warnings = []
        for stem, track in self.tracks:
            try:
                track.stop()
            except Exception as exc:
                warnings.append(f"{stem}: {exc}")
            if track.error:
                warnings.append(f"{stem}: {track.error}")
            if track.frames == 0:
                warnings.append(f"{stem}: no audio frames received")
        if self.path:
            data = {"duration_sec": round(time.monotonic() - self.started_at, 2),
                    "capture_id": self.capture_id, "meeting_room_id":self.room_id, "started_utc": self.started_utc, "clock_uncertainty_ms": None,
                    "offsets": {stem: track.offset or 0 for stem, track in self.tracks},
                    "tracks": {stem: track.path.name for stem, track in self.tracks if track.frames},
                    "warnings": warnings}
            atomic_text(self.path / "session.json", json.dumps(data, indent=2))
        return self.path, warnings
