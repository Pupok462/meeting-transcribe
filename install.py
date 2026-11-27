#!/usr/bin/env python3
"""Agent-friendly installer for Meeting Transcribe. Selects native or portable backend.

No microphone or system audio is captured by installation. No sudo is used.
Dependency downloads and the login reminder are explicit flags.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import plistlib
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path

SOURCE = Path(__file__).resolve().parent
LABEL = "io.meeting-transcribe.assistant"
MODEL_NAME = "ggml-large-v3-turbo.bin"
MODEL_URL = "https://huggingface.co/ggerganov/whisper.cpp/resolve/fb5ed9369c26eaf08392504d8446da431e0fffb9/ggml-large-v3-turbo.bin"
MODEL_SHA = "1fc70f774d38eb169993ac391eea357ef47c88757ef72ee5943879b7e8e2bc69"
RELEASE_API = "https://api.github.com/repos/OpenWhispr/openwhispr/releases/latest"
ASSET_PREFIX = "https://github.com/OpenWhispr/openwhispr/releases/download/"
BUNDLED = ("assistant.py", "record.py", "transcribe.py", "pipeline.py", "compress.py",
           "doctor.py", "install.py", "README.md", "LICENSE", "AGENTS.md", "CLAUDE.md",
           "portable.py", "portable_install.py", "desktop_audio.py", "desktop_app.py", "desktop_detector.py", "desktop_lock.py",
           "api_providers.py", "PROVIDERS.md", "collab.py", "collab_sidecar.py", "collab_bundle.py", "collab_secure.py", "collab_room.py", "collab_audio.py", "collab_align.py", "collab_merge.py", "COLLABORATION.md", "SECURITY.md", "CHANGELOG.md")
NATIVE_ARCH = "x64" if platform.machine().lower() in ("x86_64", "amd64") else "arm64"
REQUIRED_BINS = (f"whisper-server-darwin-{NATIVE_ARCH}", "macos-audio-tap")
VAD = Path("whisper-vad/ggml-silero-v5.1.2.bin")
SKILL_MARKER = "<!-- Installed by Meeting Transcribe; may be updated by its installer. -->"


@dataclass(frozen=True)
class Layout:
    home: Path

    @property
    def root(self): return self.home / "Library/Application Support/Meeting Transcribe"

    @property
    def config(self): return self.root / "install.json"

    @property
    def marker(self): return self.root / ".meeting-transcribe-install"

    @property
    def agent(self): return self.home / "Library/LaunchAgents" / (LABEL + ".plist")

    @property
    def model_dir(self): return self.root / "models"

    @property
    def run(self): return self.root / "run"

    @property
    def logs(self): return self.root / "logs"

    @property
    def recordings(self): return self.home / "Recordings/meetings"


class InstallError(RuntimeError):
    pass


def execute(args, **kwargs):
    return subprocess.run([str(x) for x in args], check=True, **kwargs)


def mac_supported():
    if platform.system() != "Darwin" or platform.machine().lower() not in ("arm64", "x86_64"):
        return False
    try:
        parts = tuple(map(int, platform.mac_ver()[0].split(".")[:2]))
        return parts >= (14, 4)
    except ValueError:
        return False


def find_brew():
    for p in (shutil.which("brew"), "/opt/homebrew/bin/brew", "/usr/local/bin/brew"):
        if p and os.access(p, os.X_OK):
            return Path(p)
    return None


def find_ffmpeg():
    for d in (Path(shutil.which("ffmpeg")).parent if shutil.which("ffmpeg") else None,
              Path("/opt/homebrew/bin"), Path("/usr/local/bin")):
        if d and all(os.access(d / p, os.X_OK) for p in ("ffmpeg", "ffprobe")):
            return d
    return None


def compatible_bin(path: Path, assistant: bool):
    return (all(os.access(path / name, os.X_OK) for name in REQUIRED_BINS)
            and (path / VAD).is_file()
            and (not assistant or os.access(path / "macos-mic-listener", os.X_OK)))


def find_bin(layout: Layout, assistant: bool):
    candidates = []
    if os.environ.get("MT_BIN_DIR"):
        candidates.append(Path(os.environ["MT_BIN_DIR"]).expanduser())
    candidates += [Path("/Applications/OpenWhispr.app/Contents/Resources/bin"),
                   layout.home / "Applications/OpenWhispr.app/Contents/Resources/bin"]
    return next((p for p in candidates if compatible_bin(p, assistant)), None)


def find_model(layout: Layout, model: str):
    candidates = []
    if os.environ.get("MT_MODEL_DIR"):
        candidates.append(Path(os.environ["MT_MODEL_DIR"]).expanduser())
    candidates += [layout.home / ".cache/openwhispr/whisper-models",
                   layout.model_dir]
    return next((p for p in candidates if (p / model).is_file()
                 and (p / model).stat().st_size > 100_000_000), None)


def digest(path):
    h = hashlib.sha256()
    with Path(path).open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def choose_dmg(assets, arch=NATIVE_ARCH):
    markers = ("arm64", "aarch64", "apple-silicon") if arch == "arm64" else ("x64", "x86_64", "intel")
    choices = [a for a in assets if str(a.get("name", "")).lower().endswith(".dmg")
               and any(k in a["name"].lower() for k in markers)
               and str(a.get("browser_download_url", "")).startswith(ASSET_PREFIX)]
    if len(choices) != 1:
        raise InstallError("Could not identify an official compatible OpenWhispr DMG. "
                           "Use the official download page: https://openwhispr.com/download")
    return choices[0]


def download(url: str, destination: Path, sha256: str):
    if not url.startswith("https://") or len(sha256) != 64:
        raise InstallError("Download requires HTTPS and a SHA-256 digest.")
    print(f"Downloading {destination.name} (this can take several minutes)...", flush=True)
    execute(["/usr/bin/curl", "--fail", "--location", "--retry", "2",
             "--proto", "=https", "--proto-redir", "=https", "--output", destination, url])
    if digest(destination) != sha256:
        raise InstallError(f"Checksum mismatch: {destination.name}. Nothing was installed.")


def install_openwhispr(layout: Layout, assistant: bool):
    target = layout.home / "Applications/OpenWhispr.app"
    if target.exists() or Path("/Applications/OpenWhispr.app").exists():
        raise InstallError("An existing OpenWhispr app does not contain compatible helpers. "
                           "Do not overwrite it; choose a compatible signed version or set MT_BIN_DIR.")
    request = urllib.request.Request(RELEASE_API, headers={"User-Agent": "MeetingTranscribeInstaller"})
    with urllib.request.urlopen(request, timeout=30) as response:
        asset = choose_dmg(json.load(response)["assets"])
    checksum = str(asset.get("digest", ""))
    if not checksum.startswith("sha256:"):
        raise InstallError("The official DMG has no published SHA-256 digest; "
                           "install it through the official OpenWhispr download page.")
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="mt-openwhispr-") as temp:
        temp = Path(temp)
        dmg = temp / "openwhispr.dmg"
        mount = temp / "mount"
        mount.mkdir()
        download(asset["browser_download_url"], dmg, checksum.removeprefix("sha256:"))
        execute(["/usr/bin/hdiutil", "attach", dmg, "-readonly", "-nobrowse",
                 "-mountpoint", mount], stdout=subprocess.DEVNULL)
        try:
            app = mount / "OpenWhispr.app"
            if not compatible_bin(app / "Contents/Resources/bin", assistant):
                raise InstallError("The official release does not contain compatible native helpers.")
            # Never remove quarantine or bypass Gatekeeper.
            execute(["/usr/bin/codesign", "--verify", "--deep", "--strict", app])
            execute(["/usr/sbin/spctl", "--assess", "--type", "execute", app])
            with tempfile.TemporaryDirectory(prefix=".mt-install-", dir=target.parent) as stage:
                staged = Path(stage) / "OpenWhispr.app"
                execute(["/usr/bin/ditto", app, staged])
                if target.exists():
                    raise InstallError("OpenWhispr appeared during install; no overwrite performed.")
                staged.rename(target)
        finally:
            execute(["/usr/bin/hdiutil", "detach", mount], stdout=subprocess.DEVNULL)
    return target / "Contents/Resources/bin"


def install_model(layout: Layout, model: str):
    if model != MODEL_NAME:
        raise InstallError(f"Automatic download supports {MODEL_NAME}. "
                           "For other models, set MT_MODEL_DIR to the existing model directory.")
    layout.model_dir.mkdir(parents=True, exist_ok=True)
    if shutil.disk_usage(layout.model_dir).free < 2_000_000_000:
        raise InstallError("At least 2 GB free disk space is required to download the model.")
    with tempfile.TemporaryDirectory(prefix=".download-", dir=layout.model_dir) as temp:
        candidate = Path(temp) / model
        download(MODEL_URL, candidate, MODEL_SHA)
        if (layout.model_dir / model).exists():
            raise InstallError("A model file already exists; verify it instead of overwriting it.")
        candidate.rename(layout.model_dir / model)
    return layout.model_dir


def atomic_write(path: Path, data: bytes, mode=0o600):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=".mt-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        os.chmod(name, mode)
        os.replace(name, path)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def env_for(layout, binary, models, ffmpeg):
    return {"MT_BIN_DIR": str(binary), "MT_MODEL_DIR": str(models),
            "MT_RECORDINGS_DIR": str(layout.recordings),
            "PATH": os.pathsep.join(dict.fromkeys([str(ffmpeg), "/opt/homebrew/bin",
                   "/usr/local/bin", "/usr/bin", "/bin", "/usr/sbin", "/sbin"]))}


def launcher_plist(layout, python, env, language, model):
    return {"Label": LABEL, "ProgramArguments": [
        str(python), str(layout.root / "assistant.py"), "--state", str(layout.run),
        "--language", language, "--model", model],
        "EnvironmentVariables": env, "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False}, "ThrottleInterval": 30,
        "ProcessType": "Background", "LimitLoadToSessionType": "Aqua",
        "StandardOutPath": str(layout.logs / "assistant.log"),
        "StandardErrorPath": str(layout.logs / "assistant.log")}


def launch_domain():
    return f"gui/{os.getuid()}"


def start_assistant(layout):
    domain = launch_domain()
    # Reinstall only our own helper, not any other recorder or launch agent.
    subprocess.run(["/bin/launchctl", "bootout", domain, str(layout.agent)],
                   capture_output=True)
    execute(["/bin/launchctl", "bootstrap", domain, layout.agent])
    for _ in range(6):
        current = subprocess.run(["/bin/launchctl", "print", domain + "/" + LABEL],
                                 capture_output=True, text=True)
        if current.returncode == 0 and "state = running" in current.stdout:
            return
        time.sleep(1)
    raise InstallError("Login reminder registered but not running. Check assistant.log and macOS login-item settings.")


def agent_skill(layout, agent):
    base = layout.home / (".agents/skills" if agent == "codex" else ".claude/skills")
    return base / "meeting-transcribe/SKILL.md"


def install_skill(layout, agent):
    destination = agent_skill(layout, agent)
    template = SOURCE / "skills/meeting-transcribe/SKILL.md"
    if not template.is_file():
        template = SOURCE / "SKILL.md"
    if not template.is_file():
        raise InstallError("Missing agent skill template.")
    contents = template.read_text().replace(
        "MEETING_TRANSCRIBE_COMMAND",
        shlex.quote(str(layout.root / "bin/meeting-transcribe")))
    contents = contents.replace("MEETING_SETUP_COMMAND", shlex.quote(str(layout.root / "bin/meeting-setup")))
    contents = contents.replace("MEETING_COLLAB_COMMAND", shlex.quote(str(layout.root / "bin/meeting-collab")))
    contents = contents.replace("MEETING_PROVIDERS_COMMAND", shlex.quote(str(layout.root / "bin/meeting-providers")))
    # Preserve the front matter at the beginning; the marker goes after it.
    contents += "\n" + SKILL_MARKER + "\n"
    if destination.exists() and SKILL_MARKER not in destination.read_text():
        print(f"Existing custom skill left untouched: {destination}")
        return False
    atomic_write(destination, contents.encode())
    print(f"Installed {agent} skill: {destination}")
    return True


def install_files(layout, python, env, language, model, collab_python=None):
    # The fixed, private installation has no dependence on the clone directory.
    for directory in (layout.root, layout.run, layout.logs):
        directory.mkdir(parents=True, exist_ok=True)
        os.chmod(directory, 0o700)
    for name in BUNDLED:
        src, dst = SOURCE / name, layout.root / name
        if src.resolve() != dst.resolve():
            atomic_write(dst, src.read_bytes())
    source_skill = SOURCE / "skills/meeting-transcribe/SKILL.md"
    if source_skill.exists():
        atomic_write(layout.root / "SKILL.md", source_skill.read_bytes())
    commands = {"transcribe": "transcribe.py", "record": "record.py",
                "compress": "compress.py", "doctor": "doctor.py", "setup": "install.py", "collab": "collab.py", "providers": "api_providers.py"}
    exports = "".join(f"export {key}={shlex.quote(value)}\n" for key, value in env.items())
    for command, script in commands.items():
        path = layout.root / "bin" / f"meeting-{command}"
        defaults = []
        if command in ("transcribe", "record"):
            defaults = ["--language", language, "--model", model]
        elif command == "doctor":
            defaults = ["--model", model]
        shell = ("#!/bin/sh\n" + exports + "exec " +
                 shlex.join([str(collab_python if command == "collab" and collab_python else python), str(layout.root / script)] + defaults) + ' "$@"\n')
        atomic_write(path, shell.encode(), 0o700)
        public = layout.home / ".local/bin" / path.name
        public.parent.mkdir(parents=True, exist_ok=True)
        if public.is_symlink() and public.resolve() == path.resolve():
            continue
        if os.path.lexists(public):
            print(f"Existing command left untouched: {public}; use {path} instead.")
        else:
            public.symlink_to(path)


def check(layout, assistant, model):
    binary = find_bin(layout, assistant)
    ffmpeg = find_ffmpeg()
    models = find_model(layout, model)
    return {"supported_mac": mac_supported(),
            "python": sys.version_info >= (3, 10),
            "ffmpeg_dir": str(ffmpeg) if ffmpeg else None,
            "native_bin_dir": str(binary) if binary else None,
            "model_dir": str(models) if models else None,
            "model": model, "assistant_requested": assistant,
            "installed": layout.config.is_file()}


def status(layout):
    config = json.loads(layout.config.read_text()) if layout.config.exists() else None
    info = subprocess.run(["/bin/launchctl", "print", launch_domain() + "/" + LABEL],
                          capture_output=True, text=True) if mac_supported() else None
    live = bool(info and info.returncode == 0)
    running = bool(live and "state = running" in info.stdout)
    print(json.dumps({"configuration": config, "assistant_loaded": live, "assistant_running": running,
                      "recordings": str(layout.recordings),
                      "permissions_verified": False}, indent=2))
    return 0 if config else 1


def ensure_collab_runtime(layout, python, requested, install_deps):
    venv = layout.root / "collab-venv"
    executable = venv / "bin/python"
    def ready():
        return executable.is_file() and subprocess.run(
            [str(executable), "-c", "import cryptography, numpy"], capture_output=True).returncode == 0
    if ready():
        return executable
    if not requested:
        return None
    if not install_deps:
        raise InstallError("Collaboration dependencies missing. Re-run with --collab --install-deps.")
    execute([python, "-m", "venv", venv])
    execute([executable, "-m", "pip", "install", "--only-binary=:all:",
             "cryptography>=41", "numpy>=1.24"])
    if not ready():
        raise InstallError("Collaboration dependencies could not import.")
    return executable


def install(layout, args):
    report = check(layout, args.assistant, args.model)
    print(json.dumps(report, indent=2))
    if args.dry_run:
        print("Dry-run: no files, packages, or login items changed.")
        return 0
    if not report["supported_mac"] or not report["python"]:
        raise InstallError("Requires macOS 14.4+, Apple Silicon or Intel, Python 3.10+.")
    if layout.root.exists() and not layout.marker.is_file() and not layout.config.exists() and any(layout.root.iterdir()):
        raise InstallError(f"Installation directory exists without an installer manifest: {layout.root}")
    ffmpeg = find_ffmpeg()
    binary = find_bin(layout, args.assistant)
    models = find_model(layout, args.model)
    if not (ffmpeg and binary and models) and not args.install_deps:
        raise InstallError("Missing dependencies. Re-run with --install-deps after approving the official downloads.")
    atomic_write(layout.marker, b"Meeting Transcribe installation\n")
    if not ffmpeg:
        brew = find_brew()
        if not brew:
            raise InstallError("Homebrew is missing. Have your agent install Homebrew from https://brew.sh "
                               "with your approval, then re-run.")
        execute([brew, "install", "ffmpeg"])
        ffmpeg = find_ffmpeg()
    if not binary:
        binary = install_openwhispr(layout, args.assistant)
    if not models:
        models = install_model(layout, args.model)
    if not ffmpeg or not binary or not models:
        raise InstallError("Dependency installation did not produce usable files.")
    if args.assistant and layout.agent.exists():
        old = plistlib.loads(layout.agent.read_bytes())
        if old.get("Label") != LABEL or str(layout.root / "assistant.py") not in old.get("ProgramArguments", []):
            raise InstallError(f"An unrelated login item occupies {layout.agent}; not replacing it.")
    # Keep the stable Homebrew/OS executable path instead of resolving it to
    # a versioned Cellar directory that can disappear on the next brew cleanup.
    base_python = Path(getattr(sys, "_base_executable", sys.executable)).absolute()
    preferred_python = Path("/usr/local/bin/python3" if NATIVE_ARCH == "x64" else "/opt/homebrew/bin/python3")
    python = preferred_python if os.access(preferred_python, os.X_OK) else base_python
    execute([python, "-c", "import sys; assert sys.version_info >= (3, 10)"],
            stdout=subprocess.DEVNULL)
    env = env_for(layout, binary, models, ffmpeg)
    collab_python = ensure_collab_runtime(layout, python, getattr(args, "collab", False), args.install_deps)
    install_files(layout, python, env, args.language, args.model, collab_python=collab_python)
    config = {"version": "0.6.0", "collaboration": bool(collab_python), "assistant": args.assistant or layout.agent.exists(),
              "python": str(python), "environment": env,
              "language": args.language, "model": args.model,
              "agents": args.agent}
    atomic_write(layout.config, json.dumps(config, indent=2).encode())
    for agent in dict.fromkeys(args.agent):
        install_skill(layout, agent)
    if args.assistant:
        atomic_write(layout.agent, plistlib.dumps(launcher_plist(layout, python, env, args.language, args.model)))
        start_assistant(layout)
    elif layout.agent.exists():
        print("Existing login reminder unchanged; run install.py disable-assistant if you want to stop it.")
    print(f"Installed in {layout.root}\n"
          "Grant microphone and system-audio permissions to the capture tools when macOS asks. "
          "Use a consensual short test call before relying on recordings.\n"
          f"Commands: {layout.root / 'bin'}\n"
          "The assistant only offers recording after microphone activity; it never captures automatically.")
    return 0



def update_args(layout, args):
    """Build an update from the existing installation, not fresh defaults."""
    if not layout.config.is_file():
        raise InstallError("No installed configuration. Use install first.")
    cfg = json.loads(layout.config.read_text())
    agents = []
    for agent in ("codex","claude"):
        path = agent_skill(layout, agent)
        if agent in cfg.get("agents", []) or (path.is_file() and SKILL_MARKER in path.read_text()):
            agents.append(agent)
    return argparse.Namespace(assistant=bool(cfg.get("assistant",layout.agent.exists())),
        model=cfg["model"],language=cfg["language"],collab=bool(cfg.get("collaboration",False)),
        agent=agents,dry_run=args.dry_run,install_deps=args.install_deps)


def update(layout,args):
    new = update_args(layout,args)
    if not args.dry_run and layout.run.is_dir():
        # Never restart the login reminder during a currently leased recording.
        for lease in layout.run.glob("*.json"):
            try:
                if json.loads(lease.read_text()).get("expires",0) > time.monotonic():
                    raise InstallError("A consented recording is active. Finish the meeting before updating.")
            except (OSError,ValueError,TypeError):
                continue
    return install(layout,new)

def main():
    # Same agent command on every OS. Keep the existing optimized macOS
    # implementation; use portable Python components elsewhere.
    if not mac_supported() or "--portable" in sys.argv[1:]:
        import portable_install
        return portable_install.main([a for a in sys.argv[1:] if a != "--portable"])
    os.umask(0o077)
    p = argparse.ArgumentParser(description=__doc__)
    sub = p.add_subparsers(dest="command", required=True)
    for cmd in ("check", "install"):
        q = sub.add_parser(cmd)
        q.add_argument("--assistant", action="store_true",
                       help="Enable login-time meeting reminders with per-meeting consent.")
        q.add_argument("--model", default=MODEL_NAME)
        if cmd == "install":
            q.add_argument("--install-deps", action="store_true",
                           help="Authorize official dependency downloads and Homebrew FFmpeg installation.")
            q.add_argument("--collab", action="store_true", help="Install offline collaboration dependencies in a private environment.")
            q.add_argument("--language", default="auto")
            q.add_argument("--agent", action="append", choices=("codex", "claude"), default=[])
            q.add_argument("--dry-run", action="store_true")
    q = sub.add_parser("update", help="Update from this checked-out release, preserving installed settings.")
    q.add_argument("--install-deps",action="store_true")
    q.add_argument("--dry-run",action="store_true")
    sub.add_parser("status")
    sub.add_parser("disable-assistant", help="Stop this app's login reminder; do not delete recordings.")
    args = p.parse_args()
    layout = Layout(Path.home())
    try:
        if args.command == "check":
            report = check(layout, args.assistant, args.model)
            print(json.dumps(report, indent=2))
            return 0 if all(report[k] for k in ("supported_mac", "python", "ffmpeg_dir", "native_bin_dir", "model_dir")) else 1
        if args.command == "install":
            return install(layout, args)
        if args.command == "update":
            return update(layout,args)
        if args.command == "status":
            return status(layout)
        if layout.agent.exists():
            current = plistlib.loads(layout.agent.read_bytes())
            if current.get("Label") != LABEL or str(layout.root / "assistant.py") not in current.get("ProgramArguments", []):
                raise InstallError("Refusing to change an unrelated login item.")
            subprocess.run(["/bin/launchctl", "bootout", launch_domain(), str(layout.agent)], capture_output=True)
            layout.agent.unlink()
        if layout.config.exists():
            config = json.loads(layout.config.read_text())
            config["assistant"] = False
            atomic_write(layout.config, json.dumps(config, indent=2).encode())
        print("Meeting reminder disabled. Recordings and transcripts preserved.")
        return 0
    except (InstallError, OSError, subprocess.SubprocessError, ValueError) as exc:
        print(f"Setup incomplete: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
