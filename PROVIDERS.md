# Optional API providers

Install once and use local Whisper by default. To add an API, ask your local
coding agent: **"Configure an optional provider profile for [provider/model],
using my secret store or named environment variable. Do not send real data."**

API keys are not interchangeable: a key authenticates to its issuing service;
the adapter must speak that provider's protocol. Profiles separate the protocol,
endpoint, model and credential reference. The same profiles work in both native
macOS and portable Windows/Linux/macOS. The portable GUI offers profile
selectors and asks separately before each audio or transcript upload. The login
reminder and background recording default to local ASR; no API runs automatically.

## Configure

```sh
meeting-providers presets
meeting-providers add my-polza --preset polza-stt --model openai/whisper-large-v3-turbo --key-env POLZA_API_KEY
meeting-providers add my-notes --preset openrouter-chat --model YOUR_MODEL --key-env OPENROUTER_API_KEY
meeting-providers list
meeting-providers show my-polza
```

Supported adapter contracts:

| Adapter | Typical services | Input |
| --- | --- | --- |
| openai-stt | OpenAI, Polza, Groq, compatible Azure or self-hosted endpoints | Multipart audio transcription |
| deepgram-stt | Deepgram prerecorded/audio REST | PCM WAV body |
| openai-chat | OpenAI, Polza, OpenRouter, Groq, compatible Ollama/vLLM/LM Studio | Chat Completions |
| anthropic-chat | Claude Messages API | Text |
| gemini-chat | Gemini generateContent | Text |

Presets list exact destinations and default environment-variable names. Select
a valid model ID from the provider's own catalog. These are protocol adapters;
not all provider/model combinations are guaranteed compatible. File-based
transcription (not live streaming) is implemented. No real key is bundled.

An arbitrary compatible endpoint can be registered explicitly:

```sh
meeting-providers add internal --adapter openai-chat --endpoint http://127.0.0.1:11434/v1/chat/completions --model YOUR_LOCAL_MODEL --auth none
meeting-providers add custom-stt --adapter openai-stt --endpoint https://your-trusted-host.example/v1/audio/transcriptions --model YOUR_MODEL --auth header:x-api-key --key-env PRIVATE_STT_KEY
```

Auth styles: bearer, token, header:NAME, none. The optional max-tokens
setting is sent by the Claude and Gemini adapters; compatible Chat Completions
endpoints use their own default output limit. URLs must use HTTPS, except
explicit localhost HTTP. URL credentials, arbitrary query parameters (except
api-version), redirects and automatic proxies are rejected. The built-in
Gemini adapter uses a model placeholder in its URL. For other protocols add
a dedicated adapter; an arbitrary API key alone does not identify a protocol.
No automatic failover to a different endpoint/model is allowed.

### Keys

Use a named environment variable supplied via your OS/organization's secret
store, or `--prompt-key` for interactive hidden entry. Do not paste keys into
chat, commands, profiles, transcripts, or repository files. Environment
variables must be available to the process running the command/GUI; restart
the GUI normally after changing its environment. Profiles contain only metadata.

Optional `--keyring` stores a key in a supported OS credential store. Install
the optional keyring dependency into the exact runtime Python interpreter
(e.g. the portable venv; the project extra is `.[providers]`). Choose
`--keyring` while creating a profile, then run
`meeting-providers key-set PROFILE` interactively. Unknown or plaintext
fallback stores are refused. If no supported vault is available, use an
environment variable or interactive prompt instead. Removing a profile does
not delete the external credential from your vault/environment.

### Test (no personal data)

```sh
meeting-providers test my-polza --allow-test-request
```

This sends one synthetic silent WAV (or a short synthetic prompt) and may incur
a provider charge. No actual meeting content is used. Some speech models reject
silence; a successful request checks the selected protocol, not ASR quality.

## Use for one specific recording

After all relevant participants authorize the specified external endpoint:

```sh
meeting-transcribe --session /path/to/session --stt-provider my-polza --allow-audio-upload
meeting-transcribe --session /path/to/session --notes-provider my-notes --allow-transcript-upload
```

Combine the flags only if both the audio destination and the separate text
destination are authorized. Native macOS may also use `--llm-repair` with
the chosen notes profile. The portable GUI resets to local ASR/no notes
after each transcription. A declined upload does not start that API.
Existing local capture and offline collaboration remain unchanged.

Each audio stream is processed separately. Long audio is normalized locally
and split into non-overlapping PCM chunks bounded below 20 MiB; adjust
`--chunk-seconds` when creating a profile (default 300). This may lose context
at chunk boundaries. A failed chunk aborts the API job without automatic
retry/fallback or publishing a partial new transcript. Existing recordings
remain intact. Notes failures do not remove a completed transcript.

Default `--response-format verbose_json` requests timed segments from compatible
models (e.g. Whisper variants). Some models only support `json`, `text` or
`diarized_json`; select the supported format. If no timestamps are returned,
text is preserved without invented times. Untimed speech is not usable for
collaborative temporal alignment; prefer timestamped STT for collaboration.
Provider speaker labels are not treated as verified identities; native local
speaker processing and per-track provenance remain separate.

## Security

No secret or server error body is written to logs or transcripts by the API
layer. There is no global API default, provider autodetection or automatic
upload on recording consent. Display the endpoint, model, exact recording and
sharing scope before user approval. Keep provider credentials local to the
device. External services may retain data, bill for processing or impose quota
and retention policies. Only send recordings/text if their use is authorized.
