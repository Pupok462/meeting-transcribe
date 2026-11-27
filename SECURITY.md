# Security and privacy

Meeting Transcribe is local-first, not a recording bot. Installation downloads
dependencies and models; the normal transcription and collaboration workflows
do not require a network. Optional LLM notes, external database integration and
file transport may disclose content: use them only with separate authorization.

## Trust model

- Obtain informed consent from all participants before audio capture. Mic activity
  is a reminder, not proof of a meeting or permission to record.
- A room is a fresh random 128-bit ID, not a title or conferencing account.
  The organizer is chosen by participants. Verify the full device fingerprints
  in a trusted channel. A signed roster is immutable for that room.
- Each room has separate Ed25519 signing and X25519 encryption keys per device.
  The fingerprint binds both keys. Invitations and roster signatures prevent
  unnoticed changes once the organizer fingerprint is verified.
- Default contributions contain own-microphone text and timing evidence.
  Reference text hashes, acoustic fingerprints, readable system text and raw
  mic audio are optional sensitive scopes. Raw system audio is never exported.
- Public CLI contributions are recipient-bound AES-256-GCM ciphertext using
  ephemeral X25519 and HKDF-SHA256. The inner sender signature binds the meeting,
  recipient and scope. Wrong recipients, wrong meetings and unverified senders
  fail closed. Low-level signed archives are internal, not a transfer format.
- Room preview confirmation binds exact evidence, room, signed roster and
  scope. An export uses a private snapshot; a digest is not human consent.
  The room workflow rejects a capture previously bound to another room.
- Private keys, recordings, decrypted outputs and private room state must
  stay on a trusted local device. Transfer only the explicitly approved
  encrypted packages; do not publish invitations, keys, or transcripts.

## Limitations

This is not a guarantee against malicious or compromised devices, an
authorized recipient copying decrypted material, an attacker with access to
private keys, or a human verifying the wrong fingerprint. Encrypted packages
still reveal file size and transport metadata. Local temporary plaintext is
required for merging/audio rendering; it is kept in private temporary
directories and cleaned up during normal operation, not securely erased from
disk. Do not treat sharing a meeting room as consent to future calls. A
shared microphone is not proof of personal identity.

There is no automatic peer discovery, public relay, conferencing API
integration, or automatic forwarding. An organization can use its own private
transport and merge workstation. A local agent may itself be cloud-hosted:
do not expose transcripts to it unless the user separately authorizes that
processing.

## Reporting security issues

Do not include recordings, keys, meeting metadata, real transcripts or other
personal data in public issues. If private vulnerability reporting is enabled
on GitHub, prefer that channel; otherwise contact the repository owner
privately using an agreed channel. Report the version, affected behavior and
a synthetic minimal example only.

## Optional providers

Profiles carry metadata and credential references only. API adapters refuse redirects, remote plaintext HTTP and implicit proxy configuration. Audio and transcript upload scopes are independent, explicit and per capture; the login reminder remains local. External endpoint operators can access submitted content. See PROVIDERS.md.
