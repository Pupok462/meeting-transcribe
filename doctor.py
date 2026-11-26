#!/usr/bin/env python3
"""Dependency checks and optional synthetic ASR smoke test; never captures audio."""
import argparse
import os
import platform
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

import transcribe as T
import record as R
import assistant as A


def synthetic_smoke(model):
    """Exercise the real installed ASR with locally generated speech, not a meeting."""
    with tempfile.TemporaryDirectory(prefix="mt-smoke-") as temp:
        source = Path(temp) / "test.aiff"
        output = Path(temp) / "test.transcript.md"
        try:
            subprocess.run(["/usr/bin/say", "-v", "Samantha", "-o", str(source),
                            "This is a test of local meeting transcription."],
                           check=True, timeout=30)
            seconds = T.duration(str(source))
            if seconds < 0.5:
                raise ValueError("Synthetic audio is empty.")
            subprocess.run([sys.executable, str(Path(__file__).with_name("transcribe.py")),
                            str(source), "-l", "en", "-m", model, "--no-diarize"],
                           check=True, timeout=300)
            text = output.read_text().casefold()
            if "meeting" not in text or "test" not in text:
                raise ValueError("ASR did not recognize the expected synthetic words.")
        except (OSError, ValueError, subprocess.SubprocessError, SystemExit) as exc:
            print(f"FAIL: synthetic ASR smoke test ({exc}). "
                  "A restricted agent sandbox may block local sockets or macOS speech synthesis.")
            return False
        print("OK: synthetic ASR smoke test, no microphone or cloud used")
        return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default="ggml-large-v3-turbo.bin")
    parser.add_argument("--assistant", action="store_true")
    parser.add_argument("--smoke-test", action="store_true")
    args = parser.parse_args()
    print(f"Python: {platform.python_version()} | {platform.system()} {platform.machine()}")
    required = [
        ("Python 3.10+", sys.version_info >= (3, 10)),
        ("macOS on Apple Silicon or Intel", sys.platform == "darwin" and platform.machine() in ("arm64", "x86_64")),
        ("ffmpeg", bool(shutil.which("ffmpeg"))),
        ("ffprobe", bool(shutil.which("ffprobe"))),
        ("Whisper server", os.access(T.WHISPER, os.X_OK)),
        ("Silero VAD model", os.path.isfile(T.VAD_MODEL)),
        (f"Whisper model: {args.model}", (Path(T.MODELS) / args.model).is_file()),
    ]
    optional = [
        ("CoreAudio tap (recording)", os.access(R.TAP, os.X_OK)),
        ("Microphone activity helper (reminders)", os.access(A.LISTENER, os.X_OK)),
        ("Sherpa diarization", os.access(T.DIARIZE, os.X_OK)
         and os.path.isfile(T.SEG_MODEL) and os.path.isfile(T.EMB_MODEL)),
    ]
    if args.assistant:
        required += optional[:2]
        optional = optional[2:]
    for name, present in required:
        print(f"{'OK' if present else 'MISSING'}: {name}")
    for name, present in optional:
        print(f"{'OK' if present else 'OPTIONAL MISSING'}: {name}")
    print(f"Binary directory: {T.BIN}\nModel directory: {T.MODELS}")
    print("macOS audio permissions are not tested; grant them interactively before recording.")
    ok = all(p for _, p in required)
    if ok and args.smoke_test:
        ok = synthetic_smoke(args.model)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
