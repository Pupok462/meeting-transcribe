#!/usr/bin/env python3
"""Read-only dependency check. No microphone, network, or database access."""
import os
import platform
import shutil
import sys
from pathlib import Path

import transcribe as T
import record as R


def main():
    print(f"Python: {platform.python_version()} | {platform.system()} {platform.machine()}")
    required = [
        ("Python 3.10+", sys.version_info >= (3, 10)),
        ("Apple Silicon macOS", sys.platform == "darwin" and platform.machine() == "arm64"),
        ("ffmpeg", bool(shutil.which("ffmpeg"))),
        ("ffprobe", bool(shutil.which("ffprobe"))),
        ("Whisper server", os.access(T.WHISPER, os.X_OK)),
        ("Silero VAD model", os.path.isfile(T.VAD_MODEL)),
        ("Whisper model", bool(list(Path(T.MODELS).glob("ggml-*.bin")))),
    ]
    optional = [
        ("CoreAudio tap (recording)", os.access(R.TAP, os.X_OK)),
        ("Sherpa diarization", os.access(T.DIARIZE, os.X_OK)
         and os.path.isfile(T.SEG_MODEL) and os.path.isfile(T.EMB_MODEL)),
    ]
    for name, present in required:
        print(f"{'OK' if present else 'MISSING'}: {name}")
    for name, present in optional:
        print(f"{'OK' if present else 'OPTIONAL MISSING'}: {name}")
    print(f"Binary directory: {T.BIN}\nModel directory: {T.MODELS}")
    print("macOS audio permissions are not tested; grant them interactively before recording.")
    return 0 if all(p for _, p in required) else 1


if __name__ == "__main__":
    sys.exit(main())
