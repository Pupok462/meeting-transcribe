"""User-scoped Windows/Linux/portable macOS installer; no elevated privileges."""
from __future__ import annotations
import argparse
import importlib.util
import json
import os
import platform
import re
import plistlib
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import venv
import wave
from dataclasses import dataclass
from pathlib import Path

from desktop_lock import running
from portable import MODELS, model_ready

SOURCE = Path(__file__).resolve().parent
VERSION = "0.6.0"
MARKER = "Meeting Transcribe portable installation"
SKILL_MARKER = "<!-- Installed by Meeting Transcribe; may be updated by its installer. -->"
FILES = ("portable.py", "portable_install.py", "desktop_audio.py", "desktop_app.py",
         "desktop_detector.py", "desktop_lock.py", "pipeline.py", "install.py",
         "assistant.py", "record.py", "transcribe.py", "doctor.py", "compress.py",
         "README.md", "AGENTS.md", "CLAUDE.md", "LICENSE", "COLLABORATION.md", "SECURITY.md", "CHANGELOG.md",
         "api_providers.py", "PROVIDERS.md", "collab.py", "collab_sidecar.py", "collab_bundle.py", "collab_secure.py", "collab_room.py", "collab_audio.py", "collab_align.py", "collab_merge.py")


@dataclass(frozen=True)
class Layout:
    home: Path
    system: str
    data: Path
    config_home: Path

    @classmethod
    def current(cls):
        home = Path.home()
        system = platform.system()
        if system == "Windows":
            data = Path(os.getenv("LOCALAPPDATA", str(home / "AppData/Local")))
            conf = Path(os.getenv("APPDATA", str(home / "AppData/Roaming")))
        elif system == "Darwin":
            data, conf = home / "Library/Application Support", home / "Library"
        else:
            data = Path(os.getenv("XDG_DATA_HOME") or str(home / ".local/share"))
            conf = Path(os.getenv("XDG_CONFIG_HOME") or str(home / ".config"))
        return cls(home, system, data, conf)

    @property
    def root(self):
        return self.data / ("MeetingTranscribe" if self.system == "Windows" else
                            "Meeting Transcribe Portable" if self.system == "Darwin" else "meeting-transcribe")

    @property
    def recordings(self): return self.home / "Recordings/meetings"

    @property
    def manifest(self): return self.root / "install.json"

    @property
    def marker(self): return self.root / ".meeting-transcribe-install"

    @property
    def python(self):
        return self.root / "venv" / ("Scripts/python.exe" if self.system == "Windows" else "bin/python")

    @property
    def gui_python(self):
        p = self.python.with_name("pythonw.exe") if self.system == "Windows" else self.python
        return p if p.exists() else self.python

    @property
    def lock(self): return self.root / "run/desktop.lock"

    @property
    def startup(self):
        if self.system == "Windows":
            return self.config_home / "Microsoft/Windows/Start Menu/Programs/Startup/MeetingTranscribe.cmd"
        if self.system == "Darwin":
            return self.config_home / "LaunchAgents/io.meeting-transcribe.portable.plist"
        return self.config_home / "autostart/meeting-transcribe.desktop"

    def model(self, name): return self.root / "models" / name

    def command(self, name):
        return self.root / "bin" / (f"meeting-{name}" + (".cmd" if self.system == "Windows" else ""))


def supported(system=None, arch=None):
    system = system or platform.system()
    arch = (arch or platform.machine()).lower()
    x64 = arch in ("x86_64", "amd64")
    arm = arch in ("arm64", "aarch64")
    return (system == "Windows" and x64) or (system in ("Linux", "Darwin") and (x64 or arm))


def modules(system, reminder):
    result = ["faster_whisper", "numpy"]
    if reminder:
        if system == "Windows":
            result += ["pyaudiowpatch", "pycaw"]
        elif system == "Darwin":
            result += ["sounddevice"]
    return result


def deps(system, reminder):
    result = ["faster-whisper>=1.1,<2"]
    if reminder and system == "Windows":
        result += ["PyAudioWPatch>=0.2.12.6", "pycaw>=20240210"]
    elif reminder and system == "Darwin":
        result += ["sounddevice>=0.5,<1"]
    return result


def installed_modules(layout, reminder):
    if not layout.python.is_file():
        return False
    names = modules(layout.system, reminder)
    code = "import " + ", ".join(names)
    return subprocess.run([str(layout.python), "-c", code], capture_output=True).returncode == 0


def system_checks(layout, reminder):
    return {
        "supported": supported(layout.system),
        "python_3_10_plus": sys.version_info >= (3, 10),
        "tkinter": importlib.util.find_spec("tkinter") is not None,
        "linux_pulse_tools": layout.system != "Linux" or bool(shutil.which("pactl") and shutil.which("parec")),
        "assistant_requested": reminder,
    }


def check(layout, reminder, model):
    result = system_checks(layout, reminder)
    result.update({"installed": layout.manifest.is_file(), "dependencies": installed_modules(layout, reminder),
                   "model_ready": model_ready(layout.model(model)), "model": model,
                   "recordings": str(layout.recordings), "native_capture_verified": False})
    return result


def atomic_write(path, data, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".mt-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        if os.name != "nt":
            os.chmod(name, mode)
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def cmdline(args, system):
    if system == "Windows":
        # Windows batch wrappers run with delayed expansion disabled. Escape
        # percent characters in paths; arguments from the invoking user follow.
        def quote(value):
            value = str(value)
            if '"' in value or "\r" in value or "\n" in value:
                raise ValueError("Invalid Windows command argument.")
            trailing = len(value) - len(value.rstrip("\\"))
            return '"' + value.replace("%", "%%") + "\\" * trailing + '"'
        return " ".join(quote(a) for a in args)
    return shlex.join([str(a) for a in args])


def shell_wrapper(path, args, system):
    if system == "Windows":
        body = "@echo off\r\nsetlocal DisableDelayedExpansion\r\n" + cmdline(args, system) + " %*\r\n"
    else:
        body = "#!/bin/sh\nexec " + cmdline(args, system) + ' "$@"\n'
    atomic_write(path, body.encode("utf-8"), 0o700)


def gui_args(layout, model, language, reminder):
    args = [str(layout.gui_python), str(layout.root / "desktop_app.py"),
            "--root", str(layout.recordings), "--model-path", str(layout.model(model)),
            "--language", language, "--state-dir", str(layout.lock.parent)]
    if reminder:
        args.append("--reminders")
    return args


def desktop_exec(args):
    # Freedesktop desktop entry Exec uses double quotes and its own escaping.
    return " ".join('"' + str(a).replace("\\", "\\\\").replace('"', '\\"')
                    .replace("`", "\\`").replace("$", "\\$").replace("%", "%%") + '"' for a in args)


def startup_content(layout, args):
    if layout.system == "Windows":
        return ("@echo off\r\nREM " + MARKER + "\r\nsetlocal DisableDelayedExpansion\r\n"
                "start \"\" " + cmdline(args, "Windows") + "\r\n").encode()
    if layout.system == "Darwin":
        return plistlib.dumps({"Label": "io.meeting-transcribe.portable",
                               "ProgramArguments": args, "RunAtLoad": True,
                               "LimitLoadToSessionType": "Aqua"})
    return ("[Desktop Entry]\nType=Application\nName=Meeting Transcribe\n"
            f"Comment={MARKER}\nExec={desktop_exec(args)}\nTerminal=false\n"
            "X-GNOME-Autostart-enabled=true\n").encode()


def owns_startup(layout):
    if not layout.startup.exists():
        return True
    data = layout.startup.read_bytes()
    if layout.system == "Darwin":
        try:
            obj = plistlib.loads(data)
            return obj.get("Label") == "io.meeting-transcribe.portable" and str(layout.root / "desktop_app.py") in obj.get("ProgramArguments", [])
        except (ValueError, plistlib.InvalidFileException):
            return False
    return MARKER.encode() in data


def install_startup(layout, args):
    if not owns_startup(layout):
        raise RuntimeError(f"Unrelated startup entry already exists: {layout.startup}")
    atomic_write(layout.startup, startup_content(layout, args), 0o700)


def start_visible(layout, args):
    if layout.system == "Linux" and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
        print("No active graphical session; the recorder will open at the next desktop login.")
        return False
    if running(layout.lock):
        print("Recorder is already open; restart its window to apply configuration changes.")
        return True
    log = layout.root / "desktop.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    with log.open("ab") as f:
        subprocess.Popen(args, cwd=layout.root, stdout=f, stderr=f)
    for _ in range(8):
        time.sleep(0.5)
        if running(layout.lock):
            return True
    print(f"Recorder did not confirm startup; inspect {log}.")
    return False


def agent_skill(layout, agent):
    return layout.home / (".agents/skills" if agent == "codex" else ".claude/skills") / "meeting-transcribe/SKILL.md"


def command_ref(path, system):
    return '& "' + str(path) + '"' if system == "Windows" else shlex.quote(str(path))


def install_skill(layout, agent):
    path = agent_skill(layout, agent)
    if path.exists() and SKILL_MARKER not in path.read_text(encoding="utf-8"):
        print(f"Existing custom skill left untouched: {path}")
        return
    src = SOURCE / "skills/meeting-transcribe/SKILL.md"
    if not src.exists():
        src = SOURCE / "SKILL.md"
    body = src.read_text(encoding="utf-8").replace("MEETING_TRANSCRIBE_COMMAND", command_ref(layout.command("transcribe"), layout.system))
    body = body.replace("MEETING_SETUP_COMMAND", command_ref(layout.command("setup"), layout.system))
    body = body.replace("MEETING_COLLAB_COMMAND", command_ref(layout.command("collab"), layout.system))
    body = body.replace("MEETING_PROVIDERS_COMMAND", command_ref(layout.command("providers"), layout.system))
    body = body.replace("~/Library/Application Support/Meeting Transcribe", str(layout.root))
    body = body.replace("~/Recordings/meetings", str(layout.recordings))
    atomic_write(path, (body + "\n" + SKILL_MARKER + "\n").encode("utf-8"))


def install_files(layout, model, language, reminder, agents):
    for name in FILES:
        src, dst = SOURCE / name, layout.root / name
        if src.resolve() != dst.resolve():
            atomic_write(dst, src.read_bytes())
    template = SOURCE / "skills/meeting-transcribe/SKILL.md"
    if template.exists():
        atomic_write(layout.root / "SKILL.md", template.read_bytes())
    wrappers = {
        "transcribe": [layout.python, layout.root / "portable.py", "--model-path", layout.model(model), "--language", language],
        "record": gui_args(layout, model, language, reminder),
        "setup": [layout.python, layout.root / "portable_install.py"],
        "collab": [layout.python, layout.root / "collab.py"],
        "providers": [layout.python, layout.root / "api_providers.py"],
    }
    for name, args in wrappers.items():
        shell_wrapper(layout.command(name), args, layout.system)
    for agent in agents:
        install_skill(layout, agent)


def install(layout, args):
    info = check(layout, args.assistant, args.model)
    print(json.dumps(info, indent=2))
    if args.dry_run:
        print("Dry run: no files, downloads or startup changes.")
        return 0
    if not info["supported"] or not info["python_3_10_plus"]:
        raise RuntimeError("Supported: Windows x64, Linux x64/ARM64, and macOS x64/ARM64 with Python 3.10+ (3.11/3.12 recommended).")
    if not re.fullmatch(r"[A-Za-z]{2,4}", args.language):
        raise ValueError("Language must be auto or a short ISO language code.")
    if args.assistant and not info["tkinter"]:
        raise RuntimeError("Tk is unavailable. Install a Python distribution with Tk (Linux: distribution python3-tk package) with user approval.")
    if args.assistant and not info["linux_pulse_tools"]:
        raise RuntimeError("Install PulseAudio client utilities (e.g. Debian/Ubuntu pulseaudio-utils) and use an active PulseAudio/PipeWire-Pulse desktop session.")
    if args.assistant and not owns_startup(layout):
        raise RuntimeError(f"Unrelated startup entry already exists: {layout.startup}")
    if layout.root.exists() and any(layout.root.iterdir()) and not layout.marker.exists():
        raise RuntimeError(f"Installation directory is not owned by this project: {layout.root}")
    if not (info["dependencies"] and info["model_ready"]) and not args.install_deps:
        raise RuntimeError("Missing portable packages/model. Use --install-deps after authorizing downloads.")
    atomic_write(layout.marker, (MARKER + "\n").encode())
    if not layout.python.exists():
        venv.EnvBuilder(with_pip=True).create(str(layout.root / "venv"))
    if not installed_modules(layout, True):
        if not args.install_deps:
            raise RuntimeError("Missing capture packages; re-run with --install-deps.")
        subprocess.run([str(layout.python), "-m", "pip", "install", "--only-binary=:all:",
                        *deps(layout.system, True)], check=True)
    if not installed_modules(layout, True):
        raise RuntimeError("Portable dependencies failed to import.")
    if not model_ready(layout.model(args.model)):
        subprocess.run([str(layout.python), "-c",
                        "from portable import download_model; import sys; download_model(sys.argv[1], sys.argv[2])",
                        args.model, str(layout.model(args.model))], cwd=SOURCE, check=True)
    collab_ready = subprocess.run([str(layout.python), "-c", "import cryptography, numpy"],
                                  capture_output=True).returncode == 0
    if getattr(args, "collab", False) and not collab_ready:
        if not args.install_deps:
            raise RuntimeError("Missing collaboration packages; re-run with --collab --install-deps.")
        subprocess.run([str(layout.python), "-m", "pip", "install", "--only-binary=:all:",
                        "cryptography>=41", "numpy>=1.24"], check=True)
        collab_ready = subprocess.run([str(layout.python), "-c", "import cryptography, numpy"],
                                      capture_output=True).returncode == 0
        if not collab_ready:
            raise RuntimeError("Collaboration dependencies failed to import.")
    install_files(layout, args.model, args.language, args.assistant, args.agent)
    config = {"version": VERSION, "platform": layout.system, "model": args.model, "collaboration": collab_ready,
              "language": args.language, "assistant": args.assistant or layout.startup.exists(), "agents": args.agent,
              "commands": {name: str(layout.command(name)) for name in ("transcribe", "record", "setup", "collab", "providers")},
              "recordings": str(layout.recordings)}
    atomic_write(layout.manifest, json.dumps(config, indent=2).encode())
    if args.assistant:
        gui = gui_args(layout, args.model, args.language, True)
        install_startup(layout, gui)
        start_visible(layout, gui)
    print("Installation complete. Use the recorder window, grant OS audio permission if asked, "
          "and perform a short consensual test call before relying on it.")
    return 0


def smoke(layout):
    cfg = json.loads(layout.manifest.read_text(encoding="utf-8"))
    with tempfile.TemporaryDirectory() as d:
        audio = Path(d) / "synthetic.wav"
        with wave.open(str(audio), "wb") as f:
            f.setnchannels(1); f.setsampwidth(2); f.setframerate(16000)
            f.writeframes(b"\0\0" * 16000 * 2)
        subprocess.run([str(layout.python), str(layout.root / "portable.py"), str(audio),
                        "--model-path", str(layout.model(cfg["model"]))], check=True)
        if not audio.with_name("synthetic.transcript.md").is_file():
            raise RuntimeError("Synthetic transcript not generated.")
    print("ASR runtime smoke passed with synthetic silence. This does not test speech quality or capture permissions.")



def update_args(layout,args):
    if not layout.manifest.is_file():
        raise RuntimeError("No installed configuration. Use install first.")
    cfg = json.loads(layout.manifest.read_text(encoding="utf-8"))
    agents = []
    for agent in ("codex","claude"):
        path = agent_skill(layout,agent)
        if agent in cfg.get("agents",[]) or (path.is_file() and SKILL_MARKER in path.read_text(encoding="utf-8")):
            agents.append(agent)
    return argparse.Namespace(assistant=bool(cfg.get("assistant",layout.startup.exists())),
        model=cfg["model"],language=cfg["language"],collab=bool(cfg.get("collaboration",False)),
        agent=agents,dry_run=args.dry_run,install_deps=args.install_deps)


def update(layout,args):
    new = update_args(layout,args)
    # The GUI owns live capture and transcribing workers. Closing it normally
    # preserves existing recordings and avoids restarting a meeting.
    if not args.dry_run and layout.lock.exists() and running(layout.lock):
        raise RuntimeError("Close the Meeting Transcribe window after the current meeting/transcription, then update.")
    return install(layout,new)

def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)
    for command in ("check", "install"):
        q = sub.add_parser(command)
        q.add_argument("--assistant", action="store_true", help="Install/login-start the visible recording app.")
        q.add_argument("--model", choices=MODELS, default="small")
        if command == "install":
            q.add_argument("--install-deps", action="store_true")
            q.add_argument("--collab", action="store_true", help="Install offline collaboration dependencies.")
            q.add_argument("--language", default="auto")
            q.add_argument("--agent", action="append", choices=("codex", "claude"), default=[])
            q.add_argument("--dry-run", action="store_true")
    q = sub.add_parser("update", help="Update from this checked-out release, preserving installed settings.")
    q.add_argument("--install-deps",action="store_true")
    q.add_argument("--dry-run",action="store_true")
    sub.add_parser("status")
    sub.add_parser("smoke-test")
    sub.add_parser("disable-assistant")
    args = p.parse_args(argv)
    layout = Layout.current()
    try:
        if args.command == "check":
            info = check(layout, args.assistant, args.model)
            print(json.dumps(info, indent=2))
            return 0 if info["supported"] and info["dependencies"] and info["model_ready"] else 1
        if args.command == "install":
            return install(layout, args)
        if args.command == "update":
            return update(layout,args)
        if args.command == "status":
            cfg = json.loads(layout.manifest.read_text(encoding="utf-8")) if layout.manifest.exists() else None
            print(json.dumps({"configuration": cfg, "startup_registered": layout.startup.exists(),
                              "recorder_running": running(layout.lock) if layout.lock.exists() else False,
                              "native_capture_verified": False}, indent=2))
            return 0 if cfg else 1
        if args.command == "smoke-test":
            smoke(layout)
            return 0
        if not owns_startup(layout):
            raise RuntimeError("Refusing to remove an unrelated startup entry.")
        layout.startup.unlink(missing_ok=True)
        if layout.manifest.exists():
            cfg = json.loads(layout.manifest.read_text(encoding="utf-8"))
            cfg["assistant"] = False
            atomic_write(layout.manifest, json.dumps(cfg, indent=2).encode())
        print("Login startup disabled. Close the visible recorder to stop it now. Recordings preserved.")
        return 0
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as e:
        print(f"Setup incomplete: {e}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
