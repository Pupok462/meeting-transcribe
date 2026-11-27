"""Offline, cross-platform CTranslate2 Whisper transcription."""
from __future__ import annotations
import argparse
import json
import os
import re
import sys
import tempfile
import wave
from pathlib import Path

from collab_sidecar import from_rows as collab_track, write_session as collab_sidecar
from pipeline import LOCAL_LABEL, is_hallucination, merge_turns, render_turns, strip_leak

MODELS = ("tiny", "base", "small", "medium", "large-v3", "large-v3-turbo")


def model_ready(path):
    path = Path(path)
    return all((path / name).is_file() and (path / name).stat().st_size > 0
               for name in ("model.bin", "config.json", "tokenizer.json"))


def load_model(path, device="cpu"):
    if not model_ready(path):
        raise RuntimeError("Local model is missing. Run the installer with --install-deps.")
    # Runtime is local even if the hub has network credentials.
    os.environ["HF_HUB_OFFLINE"] = "1"
    os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
    from faster_whisper import WhisperModel
    return WhisperModel(str(path), device=device,
                        compute_type="int8" if device == "cpu" else "float16",
                        local_files_only=True)


def download_model(model, destination):
    if model not in MODELS:
        raise ValueError("Choose a supported model alias.")
    from faster_whisper.utils import download_model as fetch
    os.environ["HF_HUB_DISABLE_TELEMETRY"] = "1"
    destination = Path(destination)
    destination.mkdir(parents=True, exist_ok=True)
    fetch(model, output_dir=str(destination), use_auth_token=False)
    if not model_ready(destination):
        raise RuntimeError("Model download did not produce the required files.")


def atomic_text(path, content):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".mt-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(content)
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def rows_from_model(engine, path, language, label, shift=0):
    segments, info = engine.transcribe(str(path), language=None if language == "auto" else language,
                                       vad_filter=True, beam_size=5, condition_on_previous_text=False)
    rows = []
    for segment in segments:
        text = segment.text.strip()
        if text and not is_hallucination(text):
            rows.append((max(0, float(segment.start) + shift),
                         max(0, float(segment.end) + shift), label, text))
    return rows, str(getattr(info, "language", language) or language)


def session_tracks(session):
    session = Path(session)
    offsets = {}
    try:
        offsets = json.loads((session / "session.json").read_text(encoding="utf-8")).get("offsets", {})
    except (OSError, ValueError, AttributeError):
        pass
    tracks = []
    for stem, label in (("me", LOCAL_LABEL), ("them", "Remote speakers")):
        path = next((session / f"{stem}.{ext}" for ext in ("wav", "m4a")
                     if (session / f"{stem}.{ext}").is_file()), None)
        if path is None:
            continue
        if path.suffix == ".wav":
            try:
                with wave.open(str(path), "rb") as f:
                    if not f.getnframes():
                        continue
            except (wave.Error, EOFError):
                continue
        tracks.append((path, label, float(offsets.get(stem, 0) or 0)))
    if not tracks:
        raise RuntimeError("No usable audio tracks in this meeting folder.")
    return tracks


def transcribe(source, model_path, language="auto", session=False, device="cpu",
               output=None, keep_echo=False, engine=None):
    source = Path(source)
    tracks = session_tracks(source) if session else [(source, "Speaker", 0)]
    if not source.exists():
        raise FileNotFoundError(source)
    engine = engine if engine is not None else load_model(model_path, device)
    rows, detected = [], []
    source_tracks = []
    errors = []
    for path, label, shift in tracks:
        try:
            raw, lang = rows_from_model(engine, path, language, label, 0)
            if session:
                seconds = None
                if path.suffix == ".wav":
                    with wave.open(str(path), "rb") as wav:
                        seconds = wav.getnframes() / wav.getframerate()
                source_tracks.append(collab_track("mic" if path.name.startswith("me.") else "system",
                                                   path, raw, shift, seconds))
            rows.extend((a + shift, b + shift, who, text) for a, b, who, text in raw)
            detected.append(lang)
        except Exception as exc:
            errors.append(f"{path.name}: {exc}")
    if len(errors) == len(tracks):
        raise RuntimeError("No audio could be decoded: " + "; ".join(errors))
    if session:
        collab_sidecar(source, source_tracks, "faster-whisper", language)
    rows.sort(key=lambda r: r[0])
    if session and len(tracks) > 1 and not keep_echo:
        rows, _ = strip_leak(rows)
    rows = merge_turns(rows)
    output = Path(output) if output else (source / f"{source.name}.transcript.md" if session
                                         else source.with_name(source.stem + ".transcript.md"))
    notes = ["# Meeting transcript", f"- Source: {source.name}",
             f"- Language: {', '.join(dict.fromkeys(detected))}",
             "- Engine: local Faster Whisper (CTranslate2)",
             "- Speaker labels: microphone vs. system-audio track; remote people are not individually identified.",
             "- ASR can make mistakes. Verify important quotations against the recording."]
    notes += [f"- Warning: {error}" for error in errors]
    body = render_turns(rows) if rows else "_No speech detected._\n"
    atomic_text(output, "\n".join(notes) + "\n\n---\n\n" + body)
    return output


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("audio", nargs="?")
    p.add_argument("--session")
    p.add_argument("--model-path", default=os.environ.get("MT_PORTABLE_MODEL"))
    p.add_argument("-l", "--language", default="auto")
    p.add_argument("--device", choices=("cpu", "cuda"), default="cpu")
    p.add_argument("-o", "--output")
    p.add_argument("--keep-echo", action="store_true")
    args = p.parse_args(argv)
    if bool(args.audio) == bool(args.session):
        p.error("Choose an audio file or --session.")
    if not args.model_path:
        p.error("Specify --model-path or use the installed command.")
    try:
        output = transcribe(args.session or args.audio, args.model_path, args.language,
                            bool(args.session), args.device, args.output, args.keep_echo)
        print(output)
        return 0
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"Transcription failed: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
