# Project guidelines

- Preserve the local-first transcription behavior and the distinction between local microphone and remote/system audio.
- Keep real transcripts, audio, credentials, browser profiles, model weights, and machine-specific user configuration out of the repository.
- Tests must use synthetic fixtures only. Do not activate recording or modify an installed OpenWhispr database in tests.
- Do not enable background capture or conference auto-joining. Recording requires informed consent and an interactive session.
- LLM and database integrations remain explicit opt-ins.
- Run `python3 -m unittest discover -v` before submitting a change.
