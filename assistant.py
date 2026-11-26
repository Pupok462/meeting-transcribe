#!/usr/bin/env python3
"""Login-time, consent-first meeting reminder. This process never records audio."""
from __future__ import annotations

import argparse
import json
import os
import queue
import re
import shlex
import signal
import subprocess
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_STATE = Path.home() / "Library/Application Support/Meeting Transcribe/run"
MAX_SESSION_SECONDS = 2 * 60 * 60
LISTENER = Path(os.path.expanduser(os.getenv("MT_BIN_DIR", "/Applications/OpenWhispr.app/Contents/Resources/bin"))) / "macos-mic-listener"
# Process names only. No window titles, browser history, or calendar access.
APPS = (
    ("zoom", "Zoom"), ("microsoft teams", "Teams"), ("ms-teams", "Teams"),
    ("webex", "Webex"), ("facetime", "FaceTime"), ("slack", "Slack"),
    ("discord", "Discord"), ("telegram", "Telegram"), ("whatsapp", "WhatsApp"),
    ("google chrome", "Chrome"), ("chromium", "Chromium"), ("safari", "Safari"),
    ("firefox", "Firefox"), ("microsoft edge", "Edge"), ("brave", "Brave"),
    ("arc helper", "Arc"), ("/arc.app/", "Arc"),
)
IGNORE = ("openwhispr", "ffmpeg", "macos-mic-listener", "meeting-transcribe",
          "superwhisper", "coreaudiod", "siri", "voiceover", "python")


def classify(name: str) -> str | None:
    name = name.lower()
    if not name or any(p in name for p in IGNORE):
        return None
    return next((display for token, display in APPS if token in name), None)


def process_name(pid: int) -> str:
    try:
        return subprocess.run(["/bin/ps", "-p", str(pid), "-o", "comm="],
                              capture_output=True, text=True, timeout=3).stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return ""


@dataclass(frozen=True)
class Candidate:
    pid: int
    app: str
    generation: int
    since: float


class Detector:
    """Debounce possible calls and offer a prompt once per continuous use."""
    def __init__(self, debounce=12.0):
        self.debounce = debounce
        self.active: dict[int, Candidate] = {}
        self.prompted: set[tuple[int, int]] = set()
        self.generation = 0

    def event(self, line: str, now: float, resolve=process_name):
        m = re.match(r"MIC_(START|STOP)\s+(\d+)(?:\s|$)", line.strip())
        if not m:
            return
        action, raw_pid = m.groups()
        pid = int(raw_pid)
        if pid <= 1:
            return
        if action == "STOP":
            previous = self.active.pop(pid, None)
            if previous:
                self.prompted.discard((pid, previous.generation))
            return
        if pid in self.active:
            return
        app = classify(resolve(pid))
        if app:
            self.generation += 1
            self.active[pid] = Candidate(pid, app, self.generation, now)

    def current(self, candidate: Candidate) -> bool:
        return self.active.get(candidate.pid) == candidate

    def next_prompt(self, now: float) -> Candidate | None:
        for candidate in sorted(self.active.values(), key=lambda c: c.since):
            key = (candidate.pid, candidate.generation)
            if key not in self.prompted and now - candidate.since >= self.debounce:
                # A browser can open multiple microphone processes for one call.
                for other in self.active.values():
                    self.prompted.add((other.pid, other.generation))
                return candidate
        return None


def atomic_json(path: Path, payload):
    tmp = path.with_suffix(".tmp")
    with tmp.open("w") as f:
        json.dump(payload, f)
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def prompt(candidate: Candidate) -> bool:
    # The helper is only a microphone-activity signal, not proof of a meeting.
    # A dialog times out to Skip, and recording starts only on confirmation.
    script = """
on run argv
    set msg to item 1 of argv
    try
        set resultRecord to display dialog msg with title "Meeting Transcribe" buttons {"Skip", "Record"} default button "Skip" cancel button "Skip" giving up after 45
        if gave up of resultRecord then return "Skip"
        return button returned of resultRecord
    on error
        return "Skip"
    end try
end run
"""
    message = (f"Possible call in {candidate.app}.\n\n"
               "Start recording only if every participant has been informed and agreed. "
               "Microphone and system audio will be captured in a visible Terminal window. "
               "Ctrl-C stops recording. The recorder also stops when the detected microphone becomes inactive, or after two hours.")
    try:
        result = subprocess.run(["/usr/bin/osascript", "-e", script, message],
                                capture_output=True, text=True, timeout=50)
        return result.returncode == 0 and result.stdout.strip() == "Record"
    except (OSError, subprocess.TimeoutExpired):
        return False


def launch_console(state: Path, candidate: Candidate, language: str, model: str,
                   now: float, python: str = sys.executable) -> tuple[Path, Path]:
    """Called only after an affirmative dialog. Terminal remains visible."""
    token = uuid.uuid4().hex
    lease = state / f"{token}.json"
    launcher = state / f"{token}.command"
    atomic_json(lease, {"expires": now + 15})
    command = [python, str(HERE / "record.py"), candidate.app, "--consent",
               "--language", language, "--model", model, "--meeting-lease", str(lease)]
    runtime_env = "".join(f"export {key}={shlex.quote(os.environ[key])}\n"
                          for key in ("MT_BIN_DIR", "MT_MODEL_DIR", "MT_RECORDINGS_DIR", "PATH")
                          if key in os.environ)
    runtime_env += f"export MT_RUN_DIR={shlex.quote(str(state.resolve()))}\n"
    launcher.write_text("#!/bin/sh\n" + runtime_env +
                        "printf '\\033]0;Meeting Transcribe - Recording\\007'\n"
                        "cd " + shlex.quote(str(HERE)) + "\n"
                        + shlex.join(command) + "\n"
                        "status=$?\n"
                        'if [ "$status" -ne 0 ]; then printf "\\nRecording/transcription failed. See the output above.\\n"; fi\n'
                        'printf "\\nPress Enter to close this recording console.\\n"; read -r answer\n'
                        'exit "$status"\n')
    os.chmod(launcher, 0o700)
    try:
        subprocess.run(["/usr/bin/open", "-a", "Terminal", str(launcher)],
                       check=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        lease.unlink(missing_ok=True)
        launcher.unlink(missing_ok=True)
        raise
    return lease, launcher


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state", type=Path, default=DEFAULT_STATE)
    parser.add_argument("--language", default="auto")
    parser.add_argument("--model", default="ggml-large-v3-turbo.bin")
    args = parser.parse_args()
    os.umask(0o077)
    args.state.mkdir(parents=True, exist_ok=True)
    if not os.access(LISTENER, os.X_OK):
        print("Missing OpenWhispr microphone-activity helper.", file=sys.stderr)
        return 1

    messages: queue.Queue = queue.Queue()
    detector = Detector()
    stop = threading.Event()
    proc = subprocess.Popen([str(LISTENER)], stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, text=True, bufsize=1)
    assert proc.stdout is not None

    def pump():
        for line in proc.stdout:
            messages.put(("event", line))
        messages.put(("listener-exited", None))

    threading.Thread(target=pump, daemon=True).start()
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    pending: Candidate | None = None
    last_pid_check = 0.0
    recording: tuple[Candidate, Path, Path, float] | None = None

    def ask(candidate):
        messages.put(("decision", (candidate, prompt(candidate))))

    def end_recording():
        nonlocal recording
        if recording:
            _, lease, launcher, _ = recording
            # Revoking the lease stops the foreground recorder. A forgotten
            # launcher cannot start recording without a fresh lease.
            lease.unlink(missing_ok=True)
            launcher.unlink(missing_ok=True)
            lease.with_suffix(".done").unlink(missing_ok=True)
            recording = None

    try:
        while not stop.is_set():
            now = time.time()
            try:
                kind, value = messages.get(timeout=1.0)
            except queue.Empty:
                kind, value = "", None
            now = time.time()
            if kind == "event":
                detector.event(value, now)
            elif kind == "listener-exited":
                # Fail closed: don't hold a recording open after loss of the detector.
                print("Microphone activity helper exited.", file=sys.stderr)
                return 2
            elif kind == "decision":
                candidate, accepted = value
                pending = None
                if accepted and detector.current(candidate) and recording is None:
                    try:
                        lease, launcher = launch_console(args.state, candidate, args.language, args.model, now)
                        recording = (candidate, lease, launcher, time.monotonic())
                    except (OSError, subprocess.SubprocessError) as exc:
                        print(f"Could not open recording console: {exc}", file=sys.stderr)
            # Resolve vanished processes even if a STOP event was missed.
            if now - last_pid_check >= 3:
                last_pid_check = now
                for pid, c in list(detector.active.items()):
                    if classify(process_name(pid)) != c.app:
                        detector.event(f"MIC_STOP {pid}", now)
            if recording:
                c, lease, launcher, began = recording
                if time.monotonic() - began >= MAX_SESSION_SECONDS:
                    end_recording()
                elif lease.with_suffix(".done").exists():
                    end_recording()
                elif detector.current(c):
                    # A short rolling lease; user can stop sooner with Ctrl-C.
                    if lease.exists():
                        atomic_json(lease, {"expires": now + 15})
                    else:
                        end_recording()
                else:
                    # Never renew after the exact observed mic session ends.
                    # Recorder fails closed at lease expiry (<=15 seconds).
                    if not lease.exists():
                        end_recording()
                    else:
                        try:
                            expires = json.loads(lease.read_text())["expires"]
                        except (OSError, ValueError, KeyError, TypeError):
                            expires = 0
                        if now >= expires:
                            end_recording()
            if recording is None and pending is None:
                candidate = detector.next_prompt(now)
                if candidate:
                    pending = candidate
                    threading.Thread(target=ask, args=(candidate,), daemon=True).start()
    finally:
        end_recording()
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                proc.kill()
    return 0


if __name__ == "__main__":
    sys.exit(main())
