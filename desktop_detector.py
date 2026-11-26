"""Best-effort microphone-session metadata. Never opens an audio stream."""
from __future__ import annotations
import json
import platform
import subprocess
import time

APPS = (
    ("zoom", "Zoom"), ("teams", "Teams"), ("webex", "Webex"), ("facetime", "FaceTime"),
    ("slack", "Slack"), ("discord", "Discord"), ("telegram", "Telegram"),
    ("whatsapp", "WhatsApp"), ("chrome", "Chrome"), ("chromium", "Chromium"),
    ("firefox", "Firefox"), ("safari", "Safari"), ("msedge", "Edge"),
    ("brave", "Brave"), ("opera", "Opera"),
)


def classify(name):
    value = str(name).lower()
    if any(token in value for token in ("python", "parec", "meeting-transcribe", "openwhispr")):
        return None
    return next((label for token, label in APPS if token in value), None)


def linux_candidates(records):
    out = {}
    for row in records:
        if str(row.get("corked", False)).lower() not in ("false", "no", "0"):
            continue
        props = row.get("properties") or {}
        app = classify(props.get("application.process.binary", "") + " " + props.get("application.name", ""))
        if app:
            out[f'{row["index"]}:{props.get("application.process.id", "")}'] = app
    return out


def linux_sessions():
    raw = subprocess.check_output(["pactl", "-f", "json", "list", "source-outputs"],
                                  text=True, timeout=5)
    return linux_candidates(json.loads(raw))


def windows_sessions():
    # Enumerate active capture-endpoint sessions, not speaker/render sessions.
    # COM initialization belongs to the calling worker thread.
    import comtypes
    import psutil
    from pycaw.pycaw import AudioUtilities
    from pycaw.api.audiopolicy import IAudioSessionManager2, IAudioSessionControl2
    from pycaw.constants import EDataFlow, ERole
    out = {}
    comtypes.CoInitialize()
    try:
        enumerator = AudioUtilities.GetDeviceEnumerator()
        endpoints = {}
        for role in (ERole.eMultimedia, ERole.eCommunications):
            try:
                endpoint = enumerator.GetDefaultAudioEndpoint(EDataFlow.eCapture.value, role.value)
                endpoints[endpoint.GetId()] = endpoint
            except Exception:
                continue
        if not endpoints:
            raise RuntimeError("No capture endpoint found.")
        for endpoint in endpoints.values():
            interface = endpoint.Activate(IAudioSessionManager2._iid_, comtypes.CLSCTX_ALL, None)
            manager = interface.QueryInterface(IAudioSessionManager2)
            sessions = manager.GetSessionEnumerator()
            for i in range(sessions.GetCount()):
                try:
                    control = sessions.GetSession(i).QueryInterface(IAudioSessionControl2)
                    if control.GetState() != 1:  # AudioSessionStateActive
                        continue
                    pid = control.GetProcessId()
                    if not pid:
                        continue
                    app = classify(psutil.Process(pid).name())
                    if app:
                        out[f'{pid}:{control.GetSessionInstanceIdentifier()}'] = app
                except (psutil.Error, OSError, comtypes.COMError):
                    continue
        return out
    finally:
        comtypes.CoUninitialize()


def current_sessions(system=None):
    system = system or platform.system()
    if system == "Windows":
        return windows_sessions()
    if system == "Linux":
        return linux_sessions()
    return {}


class Detector:
    def __init__(self, delay=12):
        self.delay = delay
        self.since = {}
        self.prompted = set()

    def update(self, active, now=None):
        now = time.monotonic() if now is None else now
        for key in list(self.since):
            if key not in active:
                self.since.pop(key)
                self.prompted.discard(key)
        for key in active:
            self.since.setdefault(key, now)
        for key, app in active.items():
            if key not in self.prompted and now - self.since[key] >= self.delay:
                # Multiple sessions belonging to one call must not produce duplicate prompts.
                self.prompted.update(active)
                return key, app
        return None
