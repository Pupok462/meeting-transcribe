# Meeting Transcribe

**Install once with your coding agent. Turn meetings into local, timestamped Markdown.**

Meeting Transcribe is a local-first meeting recorder and offline transcription
workflow for macOS, Windows and Linux. No cloud account or API key is required
for speech recognition. Give Codex or Claude Code a completed transcript to
extract requirements, decisions, tasks and follow-up work.

## Install with Codex, Claude Code or another local agent

Open a coding agent that can execute commands on your computer and paste:

> Install https://github.com/Pupok462/meeting-transcribe on this computer.
> Follow AGENTS.md, select the appropriate OS backend, install the official
> dependencies and local model, configure login startup and the skill for
> my agent, and verify installation. Do not record before I confirm consent
> from everyone in the meeting.

The agent handles clone, dependency installation, user-scoped installation and
configuration. You do not need to type terminal commands yourself. macOS or
Windows may still require interactive audio permissions, and an agent without
local shell access cannot install desktop software.

### Platform support (v0.6.0)

| Platform | Local ASR | System audio | Meeting reminder | Login startup |
| --- | --- | --- | --- | --- |
| macOS 14.4+ Apple Silicon | Native Whisper.cpp | CoreAudio tap | Mic activity | Yes |
| macOS 14.4+ Intel | Native Whisper.cpp x64 | CoreAudio tap | Mic activity | Yes |
| Windows x64 | Faster Whisper CPU | WASAPI loopback | Capture-session activity, best effort | Yes |
| Linux x64 / ARM64 | Faster Whisper CPU | PulseAudio or PipeWire-Pulse monitor | Source-output activity, best effort | Yes |
| Other compatible macOS via portable mode | Faster Whisper CPU | Explicitly configured virtual audio input | Manual Record | Yes |

The native version uses a compatible OpenWhispr installation and optional
Sherpa-ONNX speaker diarization. The portable version distinguishes local
microphone and remote/system tracks; it does **not** identify multiple remote
speakers individually. These are supported implementation targets, not a
guarantee of device compatibility. Windows ARM native, iOS, Android, headless
capture and remote/phone-only calls are not supported.

### What the agent installs

On macOS/Linux, use `python3`; on Windows use a local Python 3.11 or 3.12,
for example the Python launcher `py -3.12`. The command syntax is the same:

```bash
python3 install.py check --assistant
python3 install.py install --install-deps --assistant --agent codex --agent claude
python3 install.py status
```

The agent should specify only the skills the user requested. For Codex,
the skill is installed at `~/.agents/skills/meeting-transcribe/`; for Claude
Code it is installed at `~/.claude/skills/meeting-transcribe/`. Other local
agents can use the installed CLI and the repository's AGENTS.md. A new agent
session may be needed for skill discovery.

The installer chooses the optimized native backend on macOS 14.4+ (Intel or
Apple Silicon). Windows and Linux use the portable backend. To opt into the
portable backend on macOS instead, pass `--portable` before the command:

```bash
python3 install.py --portable install --install-deps --assistant --agent codex
```

Native setup reuses existing compatible OpenWhispr executables, FFmpeg and
Whisper models. It can install missing FFmpeg through Homebrew and download
the official signed OpenWhispr DMG and checksum-verified large-v3-turbo model.
Portable setup uses an isolated Python environment, public PyPI packages, and
a local CTranslate2 model (default multilingual `small`, configurable with
`--model medium` or `--model large-v3-turbo`).

Portable ASR requires no separate FFmpeg installation. Windows capture needs
WASAPI and audio permission; Linux capture needs `pactl`, `parec` and a
running PulseAudio-compatible desktop session. The portable GUI uses Tk.
If system prerequisites are missing, the agent should use the official OS
package manager or Python distribution, with the user's approval.

### Update an existing installation

Ask the agent to fetch the latest tagged release and run its installer
(with the same backend as before) using `python3 install.py update`;
use `--install-deps` only if dependencies are missing, after approval.
`--dry-run` checks the update without modifying the installation. This
preserves the selected model, language, collaboration, managed agent skills
and login preference. Update between calls; close the portable recorder
normally after transcription before upgrading. Recording data and room
identities are not removed. There is no unattended remote code updater.

### Optional API providers

Local Whisper remains the default. Configure independent STT and notes profiles
for OpenAI-compatible endpoints (Polza, Groq, OpenRouter, local servers),
Deepgram, Claude and Gemini. Key references, endpoints and models are separate.
External audio and text processing require separate authorization for each
recording. See [PROVIDERS.md](PROVIDERS.md).

### After one-time setup

1. At desktop login the meeting assistant/recorder starts.
2. On native macOS, Windows and Linux, it offers recording when recognized
   conferencing apps or browsers show sustained microphone activity.
3. Confirm that every participant agreed to recording. A visible recording
   console or window starts; choose **Stop** (or Ctrl-C on native macOS)
   whenever needed.
4. For detected calls, recording stops when the observed microphone session
   expires, with a short grace period. A two-hour safety limit applies to
   the reminder's recordings. Manual recordings require manual stop.
5. Local transcription runs automatically after capture. Files appear in
   `~/Recordings/meetings/` (`%USERPROFILE%/Recordings/meetings` on Windows).
6. Ask your agent: “Summarize my last completed meeting and extract action items.”

The reminder itself does not capture audio. There is no conference bot,
automatic joining or silent recording. Zoom, Teams, Slack, Discord, Webex,
FaceTime and browser calls (including Google Meet) are candidate applications.
Browser microphone use can cause false prompts; a muted-only call may not
be detected and muting may end a detected session. Use manual recording
when necessary. Choose the correct microphone and system output devices
in the portable GUI; on portable macOS, system audio needs a user-configured
virtual routing device. No audio routing is silently changed.

## Decentralized collaborative diarization (v0.5)

If several consenting participants run Meeting Transcribe, each device can
contribute its own precisely timestamped microphone transcript. Any peer
can merge contributions explicitly encrypted to their verified device key offline: no mandatory server, account
or external service. Optional, explicitly authorized reference fingerprints
help align clock offset and drift; optional raw own-mic WAVs can be rendered
as aligned stems. Overlapping speech, missing participants, possible echo and
uncertain attribution remain visible rather than silently guessed.

Ask your agent: **"Enable offline collaborative meeting mode; install
Meeting Transcribe with --collab and create a private room for my next call."**

A room has a random meeting ID, signed invitation, immutable verified device
roster and designated organizer/merge device. Participants join once per call,
confirm the roster and then record locally. The recorder can mark each capture
with the room ID; post-call room export checks the exact recording and scope
against a preview and encrypts the package only to the organizer. Nothing is
uploaded without a separate transfer. No platform-specific access to Zoom or
Meet participant lists is required (or attempted).

See [COLLABORATION.md](COLLABORATION.md) for the complete agent-oriented
workflow, sharing scopes, pinned participant identities, alignment algorithm,
manual/UTC fallback, and output formats. Local-only is the default:
contributions are never automatically uploaded, and each scope requires
explicit authorization and an exact verified recipient fingerprint. Unrelated
devices, including other meeting members, cannot decrypt that contribution.
See [SECURITY.md](SECURITY.md) for the threat model and data-handling boundaries.
A signed device is not a verified human identity; authorized recipients can
read and copy their decrypted data, so keep private keys and merged outputs private.

## Core pipeline

```mermaid
flowchart TD
    A["Consent / existing audio"] --> B["Microphone + system tracks"]
    B --> C["Offline Whisper"]
    C --> D["Timestamp merge + echo filtering"]
    D --> E["Markdown transcript"]
    E --> F["Codex / Claude / other agent"]
```

- Two-track recording separates the local mic from remote/system audio.
- Native backend supports Whisper large-v3 / turbo, optional Sherpa-ONNX
  diarization, voice activity detection, track alignment and echo handling.
- Portable backend uses Faster Whisper with CTranslate2 CPU inference, VAD,
  timestamped audio segments, approximate track alignment and echo filtering.
- Recordings are retained for re-transcription; no model weights or
  recordings are bundled with the repository.

## Agent commands and diagnostics

Installation prints the exact installed command paths. On native macOS
commands are under `~/Library/Application Support/Meeting Transcribe/bin`.
Typical portable locations:

| OS | Installed runtime |
| --- | --- |
| Windows | `%LOCALAPPDATA%/MeetingTranscribe` |
| Linux | `$XDG_DATA_HOME/meeting-transcribe` (default `~/.local/share/meeting-transcribe`) |
| Portable macOS | `~/Library/Application Support/Meeting Transcribe Portable` |

Ask your agent to use the installed `meeting-record` command (portable:
opens the recording window) or `meeting-transcribe` command. Examples:

```bash
# From the installed bin directory (on Windows use meeting-transcribe.cmd).
meeting-transcribe recording.m4a -l en
meeting-transcribe --session /path/to/session
```

Native macOS manual recording:
```bash
meeting-record "Sprint planning" --consent -l en
```

The agent can run the installed `meeting-setup status` to check configuration
and whether the login startup is registered. Native macOS:
`meeting-doctor --assistant --smoke-test` uses local synthetic speech.
Portable: `meeting-setup smoke-test` loads the actual model and transcribes
synthetic silence. These checks do not test microphone permission or native
capture quality. Perform a short consensual test call with your selected
input/output devices before relying on the recorder.

Ask the agent to run `meeting-setup disable-assistant` to disable login
startup without deleting recordings. On portable systems close the visible
recorder to stop it now.

## Advanced native macOS options

Run the original native scripts directly from the repository if dependencies
are present:

```bash
python3 doctor.py --assistant
python3 transcribe.py talk.wav -l ru -m ggml-large-v3-turbo.bin
python3 record.py "Sprint planning" --consent -l en
python3 transcribe.py --session /path/to/session -s 3 -l en
```

Native models and tools are provided by OpenWhispr, not bundled here.
Native-only configuration: `MT_BIN_DIR`, `MT_MODEL_DIR`,
`MT_RECORDINGS_DIR`, `MT_LOCAL_SPEAKER`, `MT_SELF_ALIASES`,
`MT_DICTIONARY_FILE`.

Native optional LLM notes require explicit opt-in and a compatible endpoint:

```bash
export MT_NOTES_URL=http://127.0.0.1:8787/v1/chat/completions
export MT_NOTES_MODEL=your-configured-model
python3 transcribe.py meeting.m4a -l en --notes
```

The endpoint may forward meeting data to a remote service. OpenWhispr database
access is disabled by default (`--use-openwhispr-dictionary` or
`--publish-openwhispr` explicitly enables the corresponding action). These
native options are not part of the portable CLI.

Native audio compression preview: `python3 compress.py --root /path/to/meetings`.
Only add `--apply` after reviewing the preview; this replaces WAVs with
lossy AAC files. Portable capture retains WAVs.

## Privacy and limitations

- Obtain informed consent from every participant before recording. Audio is
  captured only after an explicit confirmation and with a visible recorder.
- System audio may include unrelated audio. Select the correct devices and
  close unrelated audio apps. Speaker labels and ASR text may be imperfect.
- Audio and transcripts remain local by default. First-time model and
  dependency downloads need Internet access. Reading a transcript with a
  cloud-hosted agent may send it to that provider.
- Native audio capture depends on OS/device permissions. Remote conferences,
  muted microphone sessions, Bluetooth and device switching may behave
  differently. Use the manual recording option when detection fails.
- No browser profiles, credentials, private recordings or models are
  included in this repository.

## Development

```bash
python3 -m unittest discover -v
python3 -m unittest tests.test_portable tests.test_portable_install -v
```

CI tests the native code on macOS and portable code on macOS, Windows and Linux,
and exercises the portable CPU backend with a small public model and synthetic
audio. No live microphone or real meeting recordings are used. The installer
has a no-change `--dry-run` option. Physical audio devices and real conference
integration must be tested on each user's machine.

## License

MIT for this project's source and documentation. Third-party runtimes, tools
and model weights retain their own licenses.
