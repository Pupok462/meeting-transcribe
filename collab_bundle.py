"""Offline meeting invitation, pinned participant keys and signed contribution IO."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path

from collab_sidecar import SIDECAR, atomic_json, canonical, utc_millis, utc_now
from collab_audio import landmarks, wav_info, MAX_AUDIO_BYTES, MAX_ANCHORS

SCHEMA = 1
MAX_JSON = 64 * 1024 * 1024
MAX_MANIFEST = 64 * 1024
MAX_TRACK_MS = 4 * 3600 * 1000
MAX_SEGMENTS = 50_000
HEX32 = re.compile(r"^[0-9a-f]{32}$")
HEX24 = re.compile(r"^[0-9a-f]{24}$")
HEX64 = re.compile(r"^[0-9a-f]{64}$")


def require(condition, message):
    if not condition:
        raise ValueError(message)


def b64(data):
    return base64.urlsafe_b64encode(data).decode("ascii")


def unb64(value, size):
    require(isinstance(value, str) and len(value) <= size * 2, "Invalid key/signature encoding.")
    try:
        raw = base64.b64decode(value, altchars=b"-_", validate=True)
    except (ValueError, TypeError) as exc:
        raise ValueError("Invalid key/signature encoding.") from exc
    require(len(raw) == size, "Invalid key/signature length.")
    return raw


def cryptography():
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
        from cryptography.hazmat.primitives import serialization
        from cryptography.exceptions import InvalidSignature
    except ImportError as exc:
        raise RuntimeError("Install the collaboration extra: python -m pip install '.[collab]'") from exc
    return Ed25519PrivateKey, Ed25519PublicKey, serialization, InvalidSignature


def unique_keys(pairs):
    result = {}
    for k, v in pairs:
        require(k not in result, f"Duplicate JSON field: {k}")
        result[k] = v
    return result


def parse(data):
    return json.loads(data, object_pairs_hook=unique_keys,
                      parse_constant=lambda v: (_ for _ in ()).throw(ValueError("Invalid JSON number")))


def read_json(path, limit=MAX_JSON):
    path = Path(path)
    require(path.is_file() and path.stat().st_size <= limit, f"Missing or oversized JSON: {path.name}")
    return parse(path.read_bytes())


def is_int(x):
    return isinstance(x, int) and not isinstance(x, bool)


def safe_string(value, limit, label):
    require(isinstance(value, str) and 0 < len(value.strip()) <= limit, f"Invalid {label}")
    require(not any(ord(c) < 32 or ord(c) == 127 for c in value), f"Control character in {label}")
    return value.strip()


def validate_invite(invite):
    require(isinstance(invite, dict) and invite.get("schema") == SCHEMA, "Unsupported invitation schema")
    require(isinstance(invite.get("meeting_id"), str) and HEX32.fullmatch(invite["meeting_id"]), "Invalid meeting ID")
    unb64(invite.get("anchor_key"), 32)
    safe_string(invite.get("title"), 180, "meeting title")
    return invite


def create_invite(title):
    return {"schema": SCHEMA, "meeting_id": secrets.token_hex(16),
            "anchor_key": b64(secrets.token_bytes(32)),
            "title": safe_string(title, 180, "meeting title"), "created_utc": utc_now()}


def validate_member(member, meeting):
    require(isinstance(member, dict) and member.get("schema") == SCHEMA and
            set(member) == {"schema", "meeting_id", "participant_id", "public_key", "encryption_key", "name"}, "Invalid member card")
    require(member.get("meeting_id") == meeting["meeting_id"], "Member belongs to another meeting")
    public = unb64(member.get("public_key"), 32)
    encryption = unb64(member.get("encryption_key"), 32)
    require(member.get("participant_id") == hashlib.sha256(public + encryption).hexdigest()[:32], "Member key fingerprint mismatch")
    safe_string(member.get("name"), 120, "participant name")
    return member


def create_identity(invite, name):
    private_cls, _, ser, _ = cryptography()
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
    key = private_cls.generate()
    encryption_key = X25519PrivateKey.generate()
    encryption_public = encryption_key.public_key().public_bytes(ser.Encoding.Raw, ser.PublicFormat.Raw)
    encryption_private = encryption_key.private_bytes(ser.Encoding.Raw, ser.PrivateFormat.Raw, ser.NoEncryption())
    pub = key.public_key().public_bytes(ser.Encoding.Raw, ser.PublicFormat.Raw)
    member = {"schema": SCHEMA, "meeting_id": invite["meeting_id"],
              "participant_id": hashlib.sha256(pub + encryption_public).hexdigest()[:32],
              "encryption_key": b64(encryption_public), "public_key": b64(pub), "name": safe_string(name, 120, "participant name")}
    raw = key.private_bytes(ser.Encoding.Raw, ser.PrivateFormat.Raw, ser.NoEncryption())
    return {"schema": SCHEMA, "member": member, "private_key": b64(raw), "encryption_private_key": b64(encryption_private)}, member


def load_identity(path, invite):
    identity = read_json(path, MAX_MANIFEST)
    require(isinstance(identity, dict) and identity.get("schema") == SCHEMA, "Invalid private identity")
    member = validate_member(identity.get("member"), invite)
    private_cls, _, ser, _ = cryptography()
    key = private_cls.from_private_bytes(unb64(identity.get("private_key"), 32))
    require(key.public_key().public_bytes(ser.Encoding.Raw, ser.PublicFormat.Raw) == unb64(member["public_key"], 32),
            "Private key does not match participant card")
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey
    encryption_key = X25519PrivateKey.from_private_bytes(unb64(identity.get("encryption_private_key"), 32))
    require(encryption_key.public_key().public_bytes(ser.Encoding.Raw, ser.PublicFormat.Raw) == unb64(member["encryption_key"], 32),
            "Encryption private key does not match participant card")
    return member, key


def make_roster(invite, cards):
    members = {}
    for card in cards:
        card = validate_member(card, invite)
        pid = card["participant_id"]
        require(pid not in members or members[pid] == card, "Conflicting member cards")
        members[pid] = card
    require(bool(members), "Roster must include at least one verified member card")
    return {"schema": SCHEMA, "meeting_id": invite["meeting_id"],
            "members": [members[k] for k in sorted(members)]}


def load_roster(path, invite):
    roster = read_json(path, MAX_MANIFEST)
    require(isinstance(roster, dict) and roster.get("schema") == SCHEMA and roster.get("meeting_id") == invite["meeting_id"],
            "Roster belongs to another meeting or unsupported schema")
    require(isinstance(roster.get("members"), list), "Invalid roster members")
    return {c["participant_id"]: c for c in make_roster(invite, roster["members"])["members"]}


def tokens(text):
    return re.findall(r"[^\W_]+", text.casefold().replace("ё", "е"), flags=re.UNICODE)


def lexical_anchors(segments, secret):
    # 4-word shingles with approximate within-segment times. Common repetitions
    # are later rejected rather than used to force spurious synchronization.
    result = []
    for row in segments:
        words = tokens(row["text"])
        if len(words) < 4:
            continue
        start, end = row["start_ms"], row["end_ms"]
        span = max(0, end - start)
        for i in range(len(words) - 3):
            text = " ".join(words[i:i+4])
            if len(text) < 12:
                continue
            key = hmac.new(secret, ("t:" + text).encode(), hashlib.sha256).hexdigest()[:24]
            result.append([key, round(start + (i + 1.5) / len(words) * span)])
            if len(result) >= MAX_ANCHORS:
                return result
    return result


def valid_segment(row, duration):
    require(isinstance(row, dict) and set(row) == {"id", "start_ms", "end_ms", "text"}, "Invalid segment")
    require(isinstance(row.get("id"), str) and re.fullmatch(r"(mic|system)-\d{6,9}", row["id"]), "Invalid segment ID")
    a, b = row.get("start_ms"), row.get("end_ms")
    require(is_int(a) and is_int(b) and 0 <= a <= b <= duration + 1000 <= MAX_TRACK_MS + 1000 and b-a <= 180_000, "Invalid segment time")
    text = row.get("text")
    require(isinstance(text, str) and 0 < len(text.strip()) <= 16000 and "\x00" not in text, "Invalid segment text")


def validate_payload(data, scope):
    require(isinstance(data, dict) and data.get("schema") == SCHEMA, "Unsupported payload schema")
    duration = data.get("duration_ms")
    require(is_int(duration) and 0 < duration <= MAX_TRACK_MS, "Invalid epoch duration")
    utc = data.get("started_utc_ms")
    require(utc is None or (is_int(utc) and 0 < utc < 4_102_444_800_000), "Invalid UTC anchor")
    uncertain = data.get("clock_uncertainty_ms")
    require(uncertain is None or (is_int(uncertain) and 0 <= uncertain <= 86_400_000), "Invalid clock uncertainty")
    tracks = data.get("tracks")
    require(isinstance(tracks, list) and 1 <= len(tracks) <= 2, "Invalid tracks")
    seen_roles = set()
    for track in tracks:
        require(isinstance(track, dict), "Invalid track")
        role = track.get("role")
        require(role in ("mic", "system") and role not in seen_roles, "Duplicate or invalid track role")
        seen_roles.add(role)
        off, length = track.get("offset_ms"), track.get("duration_ms")
        require(is_int(off) and is_int(length) and 0 <= off <= duration and 0 <= length <= duration and off+length <= duration+1000,
                "Invalid track duration/offset")
        require(is_int(track.get("untimed",0)) and 0<=track.get("untimed",0)<=MAX_SEGMENTS, "Invalid untimed count")
        rows = track.get("segments")
        require(isinstance(rows, list) and len(rows) <= MAX_SEGMENTS, "Too many segments")
        require(role != "system" or not rows or scope.get("system_text") is True, "Unexpected system transcript")
        ids = set()
        for row in rows:
            valid_segment(row, duration)
            require(row["id"].startswith(role + "-") and row["id"] not in ids, "Duplicate or role-mismatched segment ID")
            require(row["start_ms"] + 1000 >= off and row["end_ms"] <= off + length + 1000, "Segment outside its audio track")
            ids.add(row["id"])
        anchors = track.get("anchors")
        require(isinstance(anchors, dict) and set(anchors) <= {"text", "audio"}, "Invalid anchors")
        for kind, values in anchors.items():
            require(kind != "audio" or scope.get("audio_anchors") is True, "Unexpected acoustic landmarks")
            require(role != "system" or not values or scope.get("reference_anchors") is True, "Unexpected system reference anchors")
            require(isinstance(values, list) and len(values) <= MAX_ANCHORS, "Too many anchors")
            for anchor in values:
                require(isinstance(anchor, list) and len(anchor) == 2 and isinstance(anchor[0], str) and HEX24.fullmatch(anchor[0])
                        and is_int(anchor[1]) and 0 <= anchor[1] <= duration + 1000, "Invalid anchor")
    require("mic" in seen_roles, "No local microphone track")
    return data


def track_media(session, track):
    name = track.get("media")
    require(isinstance(name, str) and re.fullmatch(r"(me|them)(?:\.full)?\.wav", name),
            "Audio landmarks/raw audio require the original PCM16 WAV track")
    require((track["role"] == "mic") == name.startswith("me."), "Media role mismatch")
    path = session / name
    require(path.is_file() and not path.is_symlink() and path.resolve().parent == session.resolve(), "Missing local audio track")
    return path


def prepare_payload(invite, session, *, reference_anchors=False, audio_anchors=False,
                    system_text=False, mic_audio=False, shared_room=False,
                    start_utc=None, clock_uncertainty_ms=None):
    session = Path(session)
    local = read_json(session / SIDECAR)
    require(local.get("schema") == SCHEMA and isinstance(local.get("capture_id"), str)
            and HEX32.fullmatch(local["capture_id"]), "Unsupported local per-track sidecar; re-transcribe the session")
    require(local.get("meeting_room_id") in (None,invite["meeting_id"]), "Capture was recorded for a different meeting room.")
    source = local.get("tracks")
    require(isinstance(source, list) and isinstance(local.get("duration_ms"), int), "Invalid local sidecar")
    secret = unb64(invite["anchor_key"], 32)
    scope = {"mic_text": True, "reference_anchors": bool(reference_anchors),
             "audio_anchors": bool(audio_anchors), "system_text": bool(system_text),
             "mic_audio": bool(mic_audio), "shared_room": bool(shared_room)}
    if audio_anchors:
        require(reference_anchors, "Acoustic landmarks require explicit reference-anchor sharing.")
    start = local.get("started_utc_ms") if start_utc is None else utc_millis(start_utc)
    if start_utc is not None:
        require(start is not None, "--start-utc must include a timezone")
    data = {"schema": SCHEMA, "duration_ms": local["duration_ms"], "started_utc_ms": start,
            "clock_uncertainty_ms": clock_uncertainty_ms if clock_uncertainty_ms is not None else local.get("clock_uncertainty_ms"),
            "stitched_legacy": bool(local.get("stitched_legacy")), "tracks": []}
    raw_path = None
    for track in source:
        role = track.get("role")
        if role not in ("mic", "system"):
            continue
        if role == "system" and not (system_text or reference_anchors):
            continue
        rows = [{k: row[k] for k in ("id", "start_ms", "end_ms", "text")}
                for row in track.get("segments", [])]
        anchors = {}
        if role == "mic" or reference_anchors:
            anchors["text"] = lexical_anchors(rows, secret)
        if audio_anchors:
            anchors["audio"] = landmarks(track_media(session, track), secret, track["offset_ms"])
        if role == "mic" and mic_audio:
            raw_path = track_media(session, track)
        data["tracks"].append({"role": role, "offset_ms": track["offset_ms"], "duration_ms": track["duration_ms"],
                               "segments": rows if role == "mic" or system_text else [], "anchors": anchors,
                               "untimed": track.get("untimed", 0)})
    validate_payload(data, scope)
    return local["capture_id"], data, scope, raw_path


def digest_stream(f):
    h = hashlib.sha256()
    size = 0
    for chunk in iter(lambda: f.read(1024 * 1024), b""):
        size += len(chunk)
        require(size <= MAX_AUDIO_BYTES, "Audio exceeds size limit")
        h.update(chunk)
    return h.hexdigest(), size


def _export_signed_archive(invite, identity, session, out, *, recipient, confirm_share=False, **options):
    require(confirm_share is True, "Explicitly confirm consent for this meeting, recipient and selected scope with --confirm-share.")
    recipient = safe_string(recipient, 180, "recipient")
    member, key = load_identity(identity, invite)
    capture, data, scope, raw_path = prepare_payload(invite, session, **options)
    payload = canonical(data)
    require(len(payload) <= MAX_JSON, "Payload exceeds size limit")
    audio = None
    if raw_path:
        info = wav_info(raw_path)
        with raw_path.open("rb") as f:
            sha, size = digest_stream(f)
        audio = dict(info, sha256=sha, size=size)
    manifest = {"schema": SCHEMA, "meeting_id": invite["meeting_id"], "member": member,
                "capture_id": capture, "payload_sha256": hashlib.sha256(payload).hexdigest(),
                "scope": scope, "mic_audio": audio, "consent": {"recipient": recipient,
                "confirmed": True}}
    signed = dict(manifest, signature=b64(key.sign(canonical(manifest))))
    out = Path(out)
    require(not out.exists(), "Output already exists; use a new contribution filename")
    out.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=".mt-bundle-", dir=out.parent)
    os.close(fd)
    try:
        with zipfile.ZipFile(temp, "w", allowZip64=True) as z:
            z.writestr("manifest.json", canonical(signed))
            z.writestr("payload.json", payload, compress_type=zipfile.ZIP_DEFLATED)
            if raw_path:
                z.write(raw_path, "mic.wav", compress_type=zipfile.ZIP_STORED)
        # Validate what was actually written, including audio digest, before publishing.
        read_bundle(Path(temp), invite, {member["participant_id"]: member})
        os.link(temp, out)  # atomic no-overwrite of contribution
    finally:
        if os.path.exists(temp):
            os.unlink(temp)
    return signed


@dataclass
class Bundle:
    path: Path
    manifest: dict
    payload: dict

    @property
    def member(self): return self.manifest["member"]

    @property
    def key(self): return self.member["participant_id"] + ":" + self.manifest["capture_id"]

    @property
    def digest(self): return hashlib.sha256(canonical(self.manifest)).hexdigest()


def read_bundle(path, invite, roster=None, allow_unpinned=False):
    path = Path(path)
    require(path.is_file() and path.stat().st_size <= MAX_AUDIO_BYTES + MAX_JSON + MAX_MANIFEST,
            "Missing/oversized contribution")
    with zipfile.ZipFile(path) as z:
        entries = z.infolist()
        names = [x.filename for x in entries]
        require(len(names) == len(set(names)) and set(names) in ({"manifest.json", "payload.json"}, {"manifest.json", "payload.json", "mic.wav"}),
                "Unexpected or duplicate archive members")
        for x in entries:
            limit = MAX_MANIFEST if x.filename == "manifest.json" else MAX_JSON if x.filename == "payload.json" else MAX_AUDIO_BYTES
            require(not x.is_dir() and 0 < x.file_size <= limit and not (x.flag_bits & 1), "Invalid archive entry size or encryption")
        manifest = parse(z.read("manifest.json"))
        require(isinstance(manifest, dict) and manifest.get("schema") == SCHEMA and manifest.get("meeting_id") == invite["meeting_id"], "Wrong meeting/schema")
        member = validate_member(manifest.get("member"), invite)
        pid = member["participant_id"]
        if roster is not None:
            require(pid in roster and roster[pid] == member, "Untrusted or changed participant key/name")
        else:
            require(allow_unpinned, "Pinned roster required; unpinned signatures only prove authorship by self-declared key")
        require(isinstance(manifest.get("capture_id"), str) and HEX32.fullmatch(manifest["capture_id"]), "Invalid epoch ID")
        _, public_cls, _, invalid_sig = cryptography()
        signature = unb64(manifest.get("signature"), 64)
        unsigned = {k: v for k, v in manifest.items() if k != "signature"}
        try:
            public_cls.from_public_bytes(unb64(member["public_key"], 32)).verify(signature, canonical(unsigned))
        except invalid_sig as exc:
            raise ValueError("Contribution signature verification failed") from exc
        scope = manifest.get("scope")
        require(isinstance(scope, dict) and set(scope) == {"mic_text", "reference_anchors", "audio_anchors", "system_text", "mic_audio", "shared_room"}
                and all(type(v) is bool for v in scope.values()) and scope["mic_text"]
                and (not scope["audio_anchors"] or scope["reference_anchors"]), "Invalid sharing scope")
        consent = manifest.get("consent")
        require(isinstance(consent, dict) and consent.get("confirmed") is True, "Missing consent acknowledgement")
        safe_string(consent.get("recipient"), 180, "recipient")
        buf = z.read("payload.json")
        require(hashlib.sha256(buf).hexdigest() == manifest.get("payload_sha256"), "Payload hash mismatch")
        data = validate_payload(parse(buf), scope)
        audio = manifest.get("mic_audio")
        require(bool(audio) == ("mic.wav" in names) == scope["mic_audio"], "Raw audio/scope mismatch")
        if audio:
            require(isinstance(audio, dict) and all(is_int(audio.get(k)) for k in ("rate", "channels", "frames", "size")),
                    "Invalid audio descriptor")
            require(8000 <= audio["rate"] <= 192000 and 1 <= audio["channels"] <= 8 and 0 < audio["frames"]
                    and audio["frames"] / audio["rate"] <= 4 * 3600 and audio["frames"]*audio["channels"]*2+44 <= audio["size"] <= MAX_AUDIO_BYTES,
                    "Invalid audio descriptor bounds")
            require(z.getinfo("mic.wav").file_size == audio["size"], "Raw audio size mismatch")
            with z.open("mic.wav") as f:
                sha, size = digest_stream(f)
            require(sha == audio.get("sha256") and size == audio["size"], "Raw audio hash mismatch")
            # Validate WAV header from the archive, without extracting any path.
            with z.open("mic.wav") as f, wave_open(f) as wav:
                require(wav.getsampwidth() == 2 and wav.getcomptype() == "NONE" and
                        wav.getframerate() == audio["rate"] and wav.getnchannels() == audio["channels"]
                        and wav.getnframes() == audio["frames"], "Raw audio format mismatch")
        return Bundle(path, manifest, data)


def wave_open(stream):
    import wave
    return wave.open(stream, "rb")
