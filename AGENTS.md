# Project guidelines

- Preserve the local-first transcription behavior and the distinction between local microphone and remote/system audio.
- Keep real transcripts, audio, credentials, browser profiles, model weights, and machine-specific user configuration out of the repository.
- Tests must use synthetic fixtures only. Do not activate recording or modify an installed OpenWhispr database in tests.
- Do not enable background capture or conference auto-joining. Recording requires informed consent and an interactive session.
- LLM and database integrations remain explicit opt-ins.
- Run `python3 -m unittest discover -v` before submitting a change.

## Installing for a local user

When a user asks an agent to install Meeting Transcribe:

1. Run `python3 install.py check --assistant` on their Apple Silicon Mac. If Python 3.10+ or Homebrew is missing, explain the dependency and follow the official installation flow only with approval. Never disable Gatekeeper or bypass OS permissions.
2. For a requested one-time setup, run `python3 install.py install --install-deps --assistant --agent codex --agent claude` (choose only the agents requested by the user). Official native dependencies and the pinned model are downloaded only when missing. The installer registers a login reminder, not a recording daemon.
3. Run `python3 install.py status`, then the installed `meeting-doctor --assistant --smoke-test` when the local sandbox permits it. Report the actual installation, reminder, and ASR smoke-test status. If another meeting recorder is installed, avoid running both on the same calls.
4. Guide the user through a consensual test call and macOS microphone/system-audio permissions. Do not grant permissions or record in their place. If tools cannot write to the user's home or access the network, report the required approval instead of circumventing it.

A possible meeting is inferred from app microphone activity; do not claim 100% detection or start recording without per-meeting consent.
