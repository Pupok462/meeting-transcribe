"""Cross-platform visible recording console. No audio before explicit consent."""
from __future__ import annotations

import argparse
import os
import platform
import queue
import re
import sys
import threading
import time

import api_providers as providers
from pathlib import Path

from desktop_audio import CaptureSession, list_devices, select_devices
from desktop_detector import Detector, current_sessions
from desktop_lock import InstanceLock
from portable import transcribe


def main(argv=None):
    import tkinter as tk
    from tkinter import ttk, messagebox, filedialog
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=str(Path.home() / "Recordings/meetings"))
    parser.add_argument("--model-path", default=os.environ.get("MT_PORTABLE_MODEL"))
    parser.add_argument("--language", default="auto")
    parser.add_argument("--reminders", action="store_true")
    parser.add_argument("--state-dir", default=str(Path.home() / ".meeting-transcribe/run"))
    args = parser.parse_args(argv)
    if not args.model_path:
        parser.error("Use the installed meeting-record launcher; model path is required.")

    lock = InstanceLock(Path(args.state_dir) / "desktop.lock")
    if not lock.acquire():
        print("Meeting Transcribe is already running.")
        return 0
    try:
        root = tk.Tk()
    except BaseException:
        lock.close()
        raise
    root.title("Meeting Transcribe — Ready")
    root.geometry("570x510")
    root.minsize(500, 470)
    frame = ttk.Frame(root, padding=16)
    frame.pack(fill="both", expand=True)
    ttk.Label(frame, text="Meeting Transcribe", font=("TkDefaultFont", 18, "bold")).pack(anchor="w")
    status = tk.StringVar(value="Ready — no audio is being captured.")
    detail = tk.StringVar(value="")
    sensor = tk.StringVar(value="Automatic reminders are disabled.")
    ttk.Label(frame, textvariable=status, wraplength=480).pack(anchor="w", pady=(8, 12))
    ttk.Label(frame, text="Microphone").pack(anchor="w")
    mic = ttk.Combobox(frame, state="readonly")
    mic.pack(fill="x")
    ttk.Label(frame, text="System audio (loopback / routed input)").pack(anchor="w", pady=(6, 0))
    remote = ttk.Combobox(frame, state="readonly")
    remote.pack(fill="x")
    only_mic = tk.BooleanVar(value=False)
    ttk.Checkbutton(frame, text="Microphone only (no remote audio)", variable=only_mic).pack(anchor="w", pady=6)
    ttk.Label(frame, text="Optional verified meeting room ID (blank = local only)").pack(anchor="w")
    room_id = tk.StringVar(value="")
    ttk.Entry(frame, textvariable=room_id).pack(fill="x", pady=(0, 6))
    ttk.Label(frame,text="Transcription provider (local is default)").pack(anchor="w")
    stt_selector=ttk.Combobox(frame,state="readonly",values=["Local Whisper"])
    stt_selector.set("Local Whisper");stt_selector.pack(fill="x")
    ttk.Label(frame,text="Optional notes provider (off is default)").pack(anchor="w")
    notes_selector=ttk.Combobox(frame,state="readonly",values=["No external notes"])
    notes_selector.set("No external notes");notes_selector.pack(fill="x")
    profile_map={}
    def refresh_profiles():
        try:
            profile_map.clear();profile_map.update(providers.load_profiles())
            stt_selector.configure(values=["Local Whisper"]+[p.name for p in profile_map.values() if p.capability=="stt"])
            notes_selector.configure(values=["No external notes"]+[p.name for p in profile_map.values() if p.capability=="notes"])
            stt_selector.set("Local Whisper");notes_selector.set("No external notes")
        except providers.ProviderError as e:
            detail.set(str(e))
    ttk.Button(frame,text="Refresh API profiles",command=refresh_profiles).pack(anchor="w",pady=(2,4))
    row = ttk.Frame(frame)
    row.pack(fill="x", pady=(6, 0))
    ttk.Label(frame, textvariable=sensor, wraplength=480).pack(anchor="w", pady=(6, 0))
    ttk.Label(frame, textvariable=detail, wraplength=480).pack(anchor="w", pady=(6, 0))

    devices = {}
    active_capture = None
    busy = False
    detector = Detector()
    detection_queue = queue.Queue()
    result_queue = queue.Queue()
    detector_busy = False
    active_key = None
    last_seen = 0.0
    started = 0.0

    def refresh():
        try:
            choices, mic_default, remote_default = list_devices()
            devices.clear()
            for d in choices:
                devices[f"{d.name} [{d.id}]"] = d
            local_options = [label for label, d in devices.items() if not d.loopback]
            remote_options = [label for label, d in devices.items() if d.loopback or platform.system() == "Darwin"]
            mic.configure(values=local_options)
            remote.configure(values=remote_options)
            mic.set(next((label for label in local_options if devices[label].id == mic_default), ""))
            remote.set(next((label for label in remote_options if devices[label].id == remote_default), ""))
            detail.set("Check the selected devices before recording.")
        except Exception as e:
            detail.set(f"Audio devices unavailable: {e}")

    def transcribe_path(path, is_session):
        nonlocal busy
        # Approval is per exact selected file/session and provider, not a
        # persistent background-upload toggle. Decline returns to local ASR.
        stt=profile_map.get(stt_selector.get())
        notes=profile_map.get(notes_selector.get())
        if stt and not messagebox.askyesno("Authorize audio transmission",
                f"Send audio from {path} to {stt.endpoint} using {stt.model}? This may incur API charges. Only approve with all participants’ authorization.",
                default="no",parent=root):
            stt=None
        if notes and not messagebox.askyesno("Authorize transcript transmission",
                f"Send the transcript of {path} to {notes.endpoint} using {notes.model}? The provider may retain data.",
                default="no",parent=root):
            notes=None
        stt_selector.set("Local Whisper");notes_selector.set("No external notes")
        busy = True
        status.set("Transcribing with authorized API — please wait…" if stt else "Transcribing locally — please wait…")
        root.title("Meeting Transcribe — Transcribing")
        start_btn.configure(state="disabled")
        stop_btn.configure(state="disabled")
        def work():
            try:
                output = transcribe(path, args.model_path, args.language, session=is_session,
                    stt_provider=stt,notes_provider=notes,allow_audio_upload=bool(stt),allow_transcript_upload=bool(notes))
                result_queue.put((True, str(output)))
            except Exception as exc:
                result_queue.put((False, str(exc)))
        threading.Thread(target=work, daemon=True).start()

    def start(name="Meeting", key=None):
        nonlocal active_capture, active_key, last_seen, started
        if busy or active_capture is not None:
            return
        try:
            local, system = select_devices(
                devices[mic.get()].id if mic.get() in devices else None,
                devices[remote.get()].id if remote.get() in devices else None,
                only_mic.get())
        except Exception as e:
            messagebox.showerror("Audio devices", str(e), parent=root)
            return
        selected_room = room_id.get().strip() or None
        if selected_room and not re.fullmatch(r"[0-9a-f]{32}",selected_room):
            messagebox.showerror("Meeting room", "Use the exact approved 32-character room ID, or leave blank.",parent=root)
            return
        binding = f"\nThis capture is marked for room {selected_room}; nothing is shared automatically." if selected_room else "\nLocal-only capture; nothing is shared automatically."
        mode = "microphone only" if system is None else "microphone and all system audio"
        title = f"Possible meeting in {name}" if key else "Consent required"
        if not messagebox.askyesno(title,
                f"Record {mode}?\n\nConfirm that all participants have been informed and agreed. "
                "Close unrelated audio apps. A visible recording status and Stop button will remain available." + binding,
                default="no", parent=root):
            return
        if key:
            try:
                if key not in current_sessions():
                    raise RuntimeError("The observed microphone session ended.")
            except Exception as exc:
                messagebox.showinfo("Meeting ended", f"{exc} No recording started.", parent=root)
                return
        root.deiconify()
        root.title("Meeting Transcribe — RECORDING")
        status.set("RECORDING — click Stop when finished.")
        root.update_idletasks()
        capture = CaptureSession(args.root, local, system, consent=True, room_id=selected_room)
        try:
            path = capture.start(name)
        except Exception as e:
            status.set("Recording did not start.")
            root.title("Meeting Transcribe — Ready")
            messagebox.showerror("Recording failed", str(e), parent=root)
            return
        active_capture = capture
        room_id.set("")  # Each new call requires its own explicit selection.
        active_key = key
        started = last_seen = time.monotonic()
        detail.set(str(path))
        start_btn.configure(state="disabled")
        stop_btn.configure(state="normal")

    def stop_capture():
        nonlocal active_capture, active_key
        if active_capture is None:
            return
        copy, active_capture = active_capture, None
        active_key = None
        status.set("Stopping audio capture…")
        root.update_idletasks()
        path, warnings = copy.stop()
        if warnings:
            detail.set("; ".join(warnings))
        if path:
            transcribe_path(path, True)
        else:
            start_btn.configure(state="normal")
            stop_btn.configure(state="disabled")

    def poll_detection():
        try:
            detection_queue.put((current_sessions(), None))
        except Exception as e:
            detection_queue.put(({}, str(e)))

    def ticker():
        nonlocal busy, detector_busy, last_seen
        now = time.monotonic()
        try:
            ok, text = result_queue.get_nowait()
            busy = False
            status.set("Transcript ready." if ok else "Transcription failed. Audio files preserved.")
            detail.set(text)
            root.title("Meeting Transcribe — Ready")
            start_btn.configure(state="normal")
        except queue.Empty:
            pass
        if args.reminders and platform.system() in ("Windows", "Linux"):
            try:
                candidates, error = detection_queue.get_nowait()
                detector_busy = False
                if error:
                    sensor.set("Auto-detection unavailable; use Record manually.")
                else:
                    sensor.set("Meeting reminders active (best effort).")
                if active_key and active_key in candidates:
                    last_seen = now
                detected = detector.update(candidates, now)
                if detected and active_capture is None and not busy:
                    key, app = detected
                    root.deiconify()
                    root.lift()
                    start(app, key)
            except queue.Empty:
                pass
            if not detector_busy:
                detector_busy = True
                threading.Thread(target=poll_detection, daemon=True).start()
        if active_capture:
            now = time.monotonic()
            elapsed = int(now - started)
            status.set(f"RECORDING {elapsed // 60:02d}:{elapsed % 60:02d} — click Stop.")
            if elapsed >= 7200 or (active_key and now - last_seen > 15):
                stop_capture()
        root.after(2000, ticker)

    def open_file():
        if active_capture is not None or busy:
            return
        path = filedialog.askopenfilename(parent=root, title="Select an audio recording")
        if path:
            transcribe_path(path, False)

    def on_close():
        if active_capture is not None:
            if messagebox.askyesno("Recording active", "Stop recording and transcribe before closing?", parent=root):
                stop_capture()
            return
        if busy:
            messagebox.showinfo("Transcribing", "Wait for transcription to finish; audio is preserved.", parent=root)
            return
        root.destroy()

    start_btn = ttk.Button(row, text="Record", command=start)
    stop_btn = ttk.Button(row, text="Stop", command=stop_capture, state="disabled")
    start_btn.pack(side="left", padx=(0, 4))
    stop_btn.pack(side="left", padx=4)
    ttk.Button(row, text="Transcribe file", command=open_file).pack(side="left", padx=4)
    ttk.Button(row, text="Refresh devices", command=refresh).pack(side="left", padx=4)
    if args.reminders and platform.system() == "Darwin":
        sensor.set("Intel/portable macOS: open the recorder manually for each call.")
    refresh()
    refresh_profiles()
    root.protocol("WM_DELETE_WINDOW", on_close)
    root.after(1000, ticker)
    try:
        root.mainloop()
    finally:
        if active_capture is not None:
            active_capture.stop()
        lock.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
