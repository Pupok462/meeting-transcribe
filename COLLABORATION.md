# Decentralized collaboration (v0.5)

## Goal

Replace the fundamental ambiguity of a single mixed remote track with signed, recipient-encrypted,
independent observations from consenting participant devices. Each peer records
and transcribes locally. An explicitly chosen peer (or an organization's own
offline workstation/server) receives contributions, aligns them, and produces
one transcript with per-device provenance. **No mandatory coordinator,
account, cloud, API key, or network service.** Any peer with the same verified
inputs can compute the same result.

A device is not a biometric identity. A shared microphone, a speaker playing
through another person's speakers, incomplete participation and distant ASR
errors mean perfect diarization is impossible. We preserve such uncertainty.

## Agent-first installation

Ask Codex or Claude Code to install Meeting Transcribe with offline
collaboration support. From the repository, the local agent uses:

```sh
python3 install.py install --install-deps --assistant --collab --agent codex
```

On Windows use a local Python (e.g. `py -3.12`) in place of python3. Use
`--agent claude` for Claude Code. Native macOS uses a separate virtual
environment for cryptography and NumPy; portable systems reuse their isolated
environment. For direct developer usage, install the project extra
`python -m pip install '.[collab]'` and use `meeting-collab`.

For a standalone local merging machine, this extra is sufficient; an audio
capture device or Whisper model is not required. No downloads or network
calls occur while joining, exporting, verifying, aligning, or merging.

## Recommended workflow: private rooms (v0.5)

Ask your local coding agent to **create a private collaborative meeting room**
or **join this meeting room invitation**. The agent can perform the room commands
below. The trusted human check of fingerprints cannot be skipped by an agent.

One room corresponds to one call and one explicitly designated organizer/merge
device (your own computer or a trusted self-hosted workstation). Each device
keeps its own private identity in the local application room directory, not in
the shared folder. No private key paths are passed around. There is no automatic
global discovery, meeting-title matching, broadcast or network transfer.

### Before the call

Organizer:

```sh
meeting-collab room create --title "Design review" --name Bob --out room.invite.json
```

Send the invitation privately to consenting participants. Communicate and
verify the full organizer fingerprint using a trusted meeting channel.
Participant:

```sh
meeting-collab room join room.invite.json --name Alice --host-fingerprint BOB_FINGERPRINT --out alice.member.json
```

Alice returns only her public member card; Bob verifies Alice's full fingerprint
out of band and admits her:

```sh
meeting-collab room approve MEETING_ID alice.member.json --fingerprint ALICE_FINGERPRINT
meeting-collab room seal MEETING_ID --out room.roster.json
```

Each participant independently accepts the organizer-signed roster, which binds
the exact invitation and device set. Check the displayed names/fingerprints.

```sh
meeting-collab room accept MEETING_ID room.roster.json
meeting-collab room status MEETING_ID
```

The organizer seals only after all consenting devices are approved.
The roster is immutable; rejoining with the same device is fine. A changed
participant set requires a new room. List already joined rooms using
`meeting-collab room list`. Lost public artifacts can be regenerated with
`room invite MEETING_ID --out ...` (organizer), `room card MEETING_ID --out ...`
or `room seal MEETING_ID --out ...` (organizer). Do not share the private
room directory.

### Record and contribute

The regular recorder stays consent-first. In the portable GUI, enter the
verified room ID in the optional room field for this call. In native macOS
manual recording, pass `--room-id MEETING_ID` together with the normal
consent flag. A marked capture cannot be exported into another room. Such
marking never authorizes sharing. Ordinary reminder recordings without a
room ID can also be explicitly associated after the call. Repeated calls
must use different rooms; the GUI clears the room selection after recording begins.

Once transcription is complete, preview the exact local capture, destination,
roster and sharing scope:

```sh
meeting-collab room preview MEETING_ID --session /path/to/session
```

Show this metadata to the user, verify the recording really belongs to that
call, and obtain direct approval. The preview returns a confirmation digest
binding the selected capture revision, room, roster, scope and organizer.
It does not display transcript text. Consent must come from the user, not
from the digest.

```sh
meeting-collab room export MEETING_ID --session /path/to/session --confirm-share PREVIEW_DIGEST --out alice.mtc
```

Optional sensitive scopes are the same as the advanced commands below; use
exactly the same flags for preview and export. Changed evidence or scope
invalidates the confirmation. Export takes a private snapshot of the
approved evidence, then produces recipient-encrypted ciphertext. A capture
already contributed through a room cannot be contributed through a different
room. The file is not uploaded by the program. Explicitly transfer it to the
organizer using your chosen private transport (e.g. local LAN share, encrypted
peer file transfer or an organization-owned secure folder). Do not place
readable outputs or private identities in a synced/shared folder.

### Merge

The organizer places the selected encrypted packages in a per-room inbox,
including their own contribution if they want their own mic evidence included.

```sh
meeting-collab room merge MEETING_ID --inbox /path/to/received --out-dir /private/path/to/new-result
```

Only the approved organizer's matching private key decrypts the packages.
The merge rejects invalid, wrongly addressed or unverified contributions;
it does not silently mix different rooms. Add `--audio-output` for explicitly
provided mic audio or `--clock-fallback` for approximate UTC alignment.
The result stays local; authorizing this merge does not authorize publishing
it to others. For a different independent merge device, use a new room or
the advanced individually addressed export flow below.

## Advanced workflow: manually managed identities and packages

The following lower-level commands remain for custom integrations, research
and explicit offline exchange. Prefer the room commands for ordinary calls.

## 1. Create a meeting and identities

The organizer sends the invitation **privately** only to consenting
participants. No global account or external service exists.

```sh
meeting-collab init --title "Design review" --out invite.json
```

Each participant creates local per-meeting Ed25519 signing and X25519 encryption keypairs. Store the
private identity **outside any shared folder**. Share only the public member
card; verify names/key fingerprints through an agreed trusted channel.

```sh
meeting-collab join invite.json --name Alice --identity alice.private.json --public-out alice.member.json
# Bob runs join on Bob's machine; share bob.member.json, never Bob's private identity.
meeting-collab roster invite.json alice.member.json bob.member.json --confirm-verified --out roster.json
```

Keep the verified roster locally on every exporting and merging device.
Verify the full fingerprint (which binds both public keys) in an authenticated
channel; never trust a roster supplied by an unknown person or a meeting title alone. A signature proves authorship by the pinned device key, not that a
person's name or every claim in their transcript is truthful.

## 2. Record and transcribe locally

Use the usual visible recording workflow after everyone consents. Both
ASR backends now produce a local `meeting.segments.json` sidecar for a
completed session: original per-track segment intervals, track offsets,
capture-epoch ID and UTC origin when known. Independent source times are
saved before single-device echo suppression, speaker labeling, duration
stretch or note generation. No data is shared automatically.

For an older session, run the current installed `meeting-transcribe --session
/path/to/session` to regenerate timestamped evidence. Do not use Markdown-only
`--reprocess` for this: Markdown does not preserve reliable end timestamps.

## 3. Explicitly export an agreed scope

Replace `BOB_FULL_FINGERPRINT` with the full fingerprint Bob confirmed in the private meeting channel; never use a display name as a recipient.

Preview the sharing scope and counts. Every participant must approve their
specific local recording, recipient fingerprint and categories of shared data.
Choose one verified device to merge. The invitation alone does not authorize
export or grant decryption access. A consent
receipt captures the exporter's acknowledgement, not legal consent on
behalf of anyone else.

```sh
meeting-collab export invite.json --identity alice.private.json --session /path/to/alice-session --roster roster.json --recipient BOB_FULL_FINGERPRINT --preview
meeting-collab export invite.json --identity alice.private.json --session /path/to/alice-session --roster roster.json --recipient BOB_FULL_FINGERPRINT --confirm-share --out alice.mtc
```

By default a bundle includes **only local-mic ASR text**, corresponding
timing information, meeting-keyed lexical cues derived from that own-mic
text, participant public key, integrity hashes and signature. No mixed
remote transcript or audio is included.

| Option | Adds to the contribution | Why |
| --- | --- | --- |
| `--reference-anchors` | Hashed system-track text cues, not readable system transcript | Align other peers' microphone observations |
| `--audio-anchors` (requires reference anchors) | Meeting-keyed spectral peak-pair fingerprints from local and system PCM16 WAVs | Stronger alignment despite ASR differences |
| `--share-system-text` | Readable remote/system transcript | Corroborate local-mic observations or preserve unidentified missing-participant speech |
| `--share-mic-audio` | Original own-mic PCM16 WAV | Render aligned stems and a mix |
| `--shared-room` | Declares mic may contain several people | Prevent false personal attribution |
| `--start-utc`, `--clock-uncertainty-ms` | Explicit legacy clock origin/known uncertainty | Optional approximate clock fallback |

For the best alignment, **if everyone consents to the specific scope**,
participants can export with both reference and acoustic anchors:

```sh
meeting-collab export invite.json --identity alice.private.json --session /path/to/alice-session --roster roster.json --recipient BOB_FULL_FINGERPRINT --reference-anchors --audio-anchors --confirm-share --out alice.mtc
```

Fingerprints are sensitive and are not anonymized; the meeting key limits
cross-meeting linkability, but recipients may recognize or guess content.
Every exported `.mtc` is **encrypted for exactly one pinned recipient** with
X25519, HKDF-SHA256 and AES-256-GCM; the signed inner archive binds the
meeting, sender, recipient and scope. Only the matching private key can
authenticate and open it. Other members of the same meeting cannot open it
without a separately authorized export. An invitation and public cards are
not decryption keys. A mistaken file transfer therefore does not expose the
transcript to an unrelated recipient. The outer file still exposes its size
and transfer metadata. Plaintext archives are rejected by the public CLI.
Transfer privately using your existing OS file-sharing mechanism. Never publish
private identity files, invitations or contributions. Raw system audio is
never included, even with acoustic anchors.

## 4. Process on the explicitly authorized peer

Explicitly transfer the agreed `.mtc` files into a local/SMB inbox or directly
to the authorized peer. A common local server may run exactly the same
merge if it has its own verified per-meeting identity and participants explicitly authorize it. There is no background uploader, discovery service or automatic
network transport; existing OS file transfer handles the exchange.

```sh
meeting-collab inspect invite.json alice.mtc --roster roster.json --identity bob.private.json
meeting-collab merge invite.json alice.mtc bob.mtc --roster roster.json --identity bob.private.json --out-dir merged
# Or process a directory of explicitly received contributions:
meeting-collab merge invite.json --inbox ./received --roster roster.json --identity bob.private.json --out-dir merged
```

Bob must be the authorized recipient of every package in this merge. To let a
different peer merge, each contributing participant must explicitly export
a separate package for that peer. Keep the merged output directory private;
it contains readable transcripts and optional audio. Decrypted temporary
archives are created in a private OS temporary directory and cleaned up.
Encryption cannot prevent an authorized recipient from copying their decrypted
transcript, or protect a compromised device/private key. Existing LLM notes
and external publication remain separate explicit opt-ins.

Add `--audio-output` if raw own-mic WAVs were included. Each connected lane
gets aligned mono stems at 16 kHz and a mono playback mix; original source
audio remains unchanged. No raw audio is generated for text-only contributions.

The result includes:

- `meeting.transcript.md`: names by verified device provenance, precise
  intervals, overlap and possible echo flags, and separate timeline lanes.
- `timeline.jsonl`: stable per-utterance IDs, original source observations,
  alternative matches and explicit alignment uncertainty.
- `report.json`: clock transforms, anchor support/span/residual, graph closure
  conflicts, disconnected lanes, missing roster members, sharing scopes,
  anonymous system observations and audio manifest if rendered.

Results are published only after input validation and successful processing.
An identical duplicate contribution is ignored; conflicting versions of one
capture epoch must be selected explicitly. The same validated inputs yield
deterministic JSONL/report output, independent of file order.

## Algorithm and failure modes

```mermaid
flowchart TD
    A["Peer A: local evidence"] --> D["Encrypted contribution inbox"]
    B["Peer B: local evidence"] --> D
    C["Peer C: local evidence"] --> D
    D --> E["Decrypt + verify roster and integrity"]
    E --> F["Robust pairwise clock fits"]
    F --> G["Graph / separate lanes"]
    G --> H["Provenance + overlap merge"]
    H --> I["Markdown / JSONL / WAV"]
```

1. Each capture has a local recording epoch. Rejoins can be submitted as
   distinct captures. A mic's segment timestamps use its own sample clock;
   local track offsets and UTC are independent metadata. We never infer a
   person's identity from the meeting title or other ASR.
2. Match rare 4-word lexical shingles and optionally time-local spectral peak
   pair fingerprints. Fit a bounded affine map via robust consensus across
   time-separated observations; statistically weak or short matching phrases
   cannot establish drift. Bidirectional mic/system observations reduce
   delivery-delay bias; asymmetric network delays remain uncertainty.
3. Build a graph of verified epochs, prefer lower-uncertainty paths, compose
   affine transforms, and report contradictory loop closure. Choose a
   deterministic reference per connected component. No evidence means a
   separate lane, **not** false synchronization.
4. Use independently owned microphones as preferred evidence; preserve
   simultaneous utterances and repeated short words. Link strong, temporally
   consistent system copies to an unambiguous mic row. Unmatched remote
   observations remain unidentified. Plausible mic leakage is flagged;
   no independent mic utterance is silently discarded.
5. Record alignment uncertainty and provenance; optional WAV rendering
   applies the same time transforms as text.

### Manual alignment and clock fallback

Own-mic-only contributions from different people often contain no common
speech evidence. For such inputs either accept separate timeline lanes, or
provide explicit paired sync marks. `inspect` returns epoch IDs. Example:

```json
[
  {"left_epoch":"LEFT_PARTICIPANT:LEFT_CAPTURE","left_ms":12500,
   "right_epoch":"RIGHT_PARTICIPANT:RIGHT_CAPTURE","right_ms":8100}
]
```

Pass that file via `--manual-anchors marks.json`. Additional well-separated
marks allow approximate drift fitting. Inconsistent manual marks are rejected.

Only add `--clock-fallback` if approximate UTC alignment is acceptable.
UTC origins do not prove synchronized clocks; the report marks approximate
transforms and high uncertainty disables automatic duplicate matching.
The optional `--reference` chooses a particular verified epoch for the first lane.

## Verification

```sh
python -m unittest tests.test_collab tests.test_collab_room -v
```

The synthetic suite verifies robust skew and drift, spectral landmarks under
gain and delay, signed bundle validation, recipient-only encryption, wrong-recipient and tamper rejection, privacy scopes, duplicate and
conflicting revision handling, deterministic merge, unknown/missing
participants, independent simultaneous speech and aligned WAV output.
Synthetic benchmark values are not guarantees of real-call diarization.
Validate on real consensual multi-device sessions before using transcripts
for high-impact decisions.

### Seeded multi-peer benchmark

Run `python -m tests.bench_collab`. It generates simulated independently
clocked recordings with drift up to ±1800 ppm, offsets up to ±3.2 s,
variable 80–550 ms delivery delays, missing remote observations, altered
words in remote ASR, and simultaneous speech. The benchmark runs the
recipient-encrypted export and merge pipeline, not a mocked merge.

Observed sample run (reference is the first device):

| Devices | Own-mic utterances retained with correct device provenance | Mean relative timing error | p95 relative timing error | Overlap pairs retained |
| ---: | ---: | ---: | ---: | ---: |
| 2 | 12/12 | 19.8 ms | 60 ms | 1/1 |
| 4 | 24/24 | 35.7 ms | 71 ms | 3/3 |
| 8 | 48/48 | 65.5 ms | 148 ms | 6/6 |

This is a text-observation simulation, **not measured real-world diarization
error rate (DER)** or speech recognition quality. The originating mic labels
are ground truth by construction. Real capture, speaker leakage, network
paths and ASR will affect the results. The separate acoustic-landmark test
uses synthetic tones changed by gain, noise and offset.
