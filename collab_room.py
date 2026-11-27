"""Private, invitation-scoped room workflow for the local collaboration CLI.

No account/discovery/network service. Public artifacts are explicit outputs.
Private identities, room state and capture bindings never enter the exchange.
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path

from collab_bundle import (
    HEX32, MAX_MANIFEST, MAX_JSON, MAX_AUDIO_BYTES, b64, create_identity, create_invite, cryptography,
    load_identity, make_roster, parse, read_json, require, unb64, validate_invite,
    validate_member, track_media,
)
from collab_secure import export_encrypted, merge_encrypted
from collab_sidecar import SIDECAR, atomic_bytes, atomic_json, canonical
from desktop_lock import InstanceLock

ROOM_SCHEMA = 1
SCOPE = ("reference_anchors", "audio_anchors", "system_text", "mic_audio", "shared_room")


def local_root():
    # Use a private, non-synced application folder. Tests pass an isolated root.
    if os.name == "nt":
        return Path(os.environ.get("LOCALAPPDATA", str(Path.home() / "AppData/Local"))) / "MeetingTranscribe" / "rooms"
    return Path.home() / ".meeting-transcribe" / "rooms"


def _private_dir(path):
    path = Path(path)
    require(not path.is_symlink(), "Private room directory must not be a symlink.")
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    require(path.is_dir() and not path.is_symlink(), "Invalid private room directory.")
    if os.name != "nt":
        path.chmod(0o700)
    return path


def _id(value):
    require(isinstance(value, str) and HEX32.fullmatch(value), "Use the exact 32-character meeting ID.")
    return value


def _signed(value, key):
    return dict(value, signature=b64(key.sign(canonical(value))))


def _verify(value, member):
    require(isinstance(value, dict), "Invalid signed room artifact.")
    _, Public, _, InvalidSignature = cryptography()
    signature = unb64(value.get("signature"), 64)
    body = {k:v for k,v in value.items() if k != "signature"}
    try:
        Public.from_public_bytes(unb64(member["public_key"], 32)).verify(signature, canonical(body))
    except InvalidSignature as exc:
        raise ValueError("Room signature verification failed.") from exc
    return body


def verify_invitation(value, expected_host):
    require(isinstance(value, dict) and set(value) == {"schema","kind","invite","host","signature"}
            and value.get("schema") == ROOM_SCHEMA and value.get("kind") == "room-invite", "Invalid room invitation.")
    invite = validate_invite(value["invite"])
    host = validate_member(value["host"], invite)
    require(host["participant_id"] == expected_host, "Host fingerprint mismatch. Verify it in the meeting's trusted channel.")
    _verify(value, host)
    return invite, host


def verify_roster(value, invitation, member):
    invite, host = verify_invitation(invitation, invitation["host"]["participant_id"])
    require(isinstance(value, dict) and set(value) == {"schema","kind","invitation_sha256","roster","signature"}
            and value.get("schema") == ROOM_SCHEMA and value.get("kind") == "room-roster", "Invalid signed room roster.")
    _verify(value, host)
    require(value["invitation_sha256"] == hashlib.sha256(canonical(invitation)).hexdigest(),
            "Roster belongs to a different invitation.")
    raw = value["roster"]
    require(isinstance(raw, dict) and raw.get("schema") == 1 and raw.get("meeting_id") == invite["meeting_id"]
            and isinstance(raw.get("members"), list) and 1 <= len(raw["members"]) <= 32, "Invalid room roster.")
    roster = make_roster(invite, raw["members"])
    require(roster == raw, "Invalid roster: duplicate or noncanonical member cards.")
    cards = {c["participant_id"]: c for c in roster["members"]}
    require(cards.get(host["participant_id"]) == host, "Verified host missing from roster.")
    require(cards.get(member["participant_id"]) == member, "Your verified device was not admitted to this room.")
    return cards


class Room:
    def __init__(self, root, meeting_id):
        self.root = Path(root)
        self.path = self.root / _id(meeting_id)
        require(self.path.is_dir() and not self.path.is_symlink(), "Room is not joined on this device.")
        self.invitation = read_json(self.path / "room.json", MAX_MANIFEST)
        self.invite, self.host = verify_invitation(self.invitation, self.invitation["host"]["participant_id"])
        require(self.invite["meeting_id"] == meeting_id, "Room state meeting mismatch.")
        self.identity = self.path / "identity.private.json"
        require(not self.identity.is_symlink(), "Private identity must not be a symlink.")
        self.member, self.key = load_identity(self.identity, self.invite)
        self.is_host = self.member == self.host
        self.sealed = self.path / "roster.signed.json"
        self.pending = self.path / "members"

    @classmethod
    def _save(cls, root, invitation, identity):
        root = _private_dir(root)
        meeting_id = invitation["invite"]["meeting_id"]
        destination = root / _id(meeting_id)
        require(not destination.exists(), "This room already exists locally; reuse its existing identity.")
        stage = Path(tempfile.mkdtemp(prefix=".room-", dir=root))
        try:
            atomic_json(stage / "room.json", invitation, replace=False)
            atomic_json(stage / "identity.private.json", identity, replace=False)
            _private_dir(stage / "members")
            # No destructive replacement, including if two joins race.
            destination.mkdir(mode=0o700)
            try:
                for child in stage.iterdir():
                    child.rename(destination / child.name)
            except BaseException:
                # Do not remove another process's room: this directory was created by us.
                shutil.rmtree(destination)
                raise
        finally:
            shutil.rmtree(stage, ignore_errors=True)
        return cls(root, meeting_id)

    @classmethod
    def create(cls, root, title, name, out):
        require(not Path(out).exists(), "Invitation output already exists.")
        invite = create_invite(title)
        identity, member = create_identity(invite, name)
        # Load the private Ed25519 key only from locally generated material.
        Private, _, _, _ = cryptography()
        signing_key = Private.from_private_bytes(unb64(identity["private_key"], 32))
        invitation = _signed({"schema":ROOM_SCHEMA,"kind":"room-invite","invite":invite,"host":member}, signing_key)
        room = cls._save(root, invitation, identity)
        atomic_json(out, invitation, replace=False)
        return room

    @classmethod
    def join(cls, root, invitation_path, host_fingerprint, name, out):
        require(not Path(out).exists(), "Member card output already exists.")
        invitation = read_json(invitation_path, MAX_MANIFEST)
        invite, _ = verify_invitation(invitation, host_fingerprint)
        identity, member = create_identity(invite, name)
        room = cls._save(root, invitation, identity)
        atomic_json(out, member, replace=False)
        return room

    def _host_only(self):
        require(self.is_host, "Only the verified room organizer can perform this action.")

    @contextmanager
    def _roster_lock(self):
        lock = InstanceLock(self.path / "roster.lock")
        require(lock.acquire(), "Room roster is being changed; retry after the other action finishes.")
        try:
            yield
        finally:
            lock.close()

    def approve(self, card_path, fingerprint):
        with self._roster_lock():
            return self._approve(card_path, fingerprint)

    def _approve(self, card_path, fingerprint):
        self._host_only()
        require(not self.sealed.exists(), "Room roster is already sealed; create a new room for a changed participant set.")
        card = validate_member(read_json(card_path, MAX_MANIFEST), self.invite)
        require(card["participant_id"] == fingerprint, "Member fingerprint mismatch. Verify it out of band.")
        require(card != self.host, "The organizer is already admitted.")
        current = self.pending / (fingerprint + ".member.json")
        if current.exists():
            require(read_json(current, MAX_MANIFEST) == card, "Conflicting member card.")
            return card
        require(len(list(self.pending.glob("*.member.json"))) < 31, "Maximum 32 participant devices including organizer.")
        atomic_json(current, card, replace=False)
        return card

    def seal(self, out):
        with self._roster_lock():
            return self._seal(out)

    def _seal(self, out):
        self._host_only()
        require(not Path(out).exists(), "Roster output already exists.")
        if self.sealed.exists():
            value = read_json(self.sealed, MAX_MANIFEST)
        else:
            members = [self.host] + [read_json(p, MAX_MANIFEST) for p in sorted(self.pending.glob("*.member.json"))]
            value = _signed({"schema":ROOM_SCHEMA,"kind":"room-roster",
                             "invitation_sha256":hashlib.sha256(canonical(self.invitation)).hexdigest(),
                             "roster":make_roster(self.invite,members)}, self.key)
            verify_roster(value, self.invitation, self.member)
            atomic_json(self.sealed, value, replace=False)
        verify_roster(value, self.invitation, self.member)
        atomic_json(out, value, replace=False)
        return value

    def accept(self, path):
        require(not self.is_host, "Organizer already owns the sealed roster.")
        value = read_json(path, MAX_MANIFEST)
        cards = verify_roster(value, self.invitation, self.member)
        if self.sealed.exists():
            require(read_json(self.sealed, MAX_MANIFEST) == value, "Room roster is immutable; create a new room for membership changes.")
        else:
            atomic_json(self.sealed, value, replace=False)
        return cards

    def roster(self):
        require(self.sealed.is_file(), "Wait for the verified organizer to seal the roster and accept it locally.")
        return verify_roster(read_json(self.sealed, MAX_MANIFEST), self.invitation, self.member)

    def status(self):
        cards = self.roster() if self.sealed.exists() else None
        pending = []
        if self.is_host and cards is None:
            pending = [read_json(p, MAX_MANIFEST) for p in sorted(self.pending.glob("*.member.json"))]
        def public(card):
            return {"name":card["name"],"fingerprint":card["participant_id"]}
        return {"meeting_id":self.invite["meeting_id"],"title":self.invite["title"],
                "role":"organizer" if self.is_host else "participant","organizer":public(self.host),
                "me":public(self.member),"sealed":cards is not None,
                "members":[public(c) for c in cards.values()] if cards is not None else [public(self.host)]+[public(c) for c in pending],
                "auto_upload":False}

    def _binding_path(self, capture):
        _id(capture)
        return self.root / "bindings" / (capture + ".json")

    def _check_binding(self, capture):
        path = self._binding_path(capture)
        if path.exists():
            require(read_json(path, MAX_MANIFEST).get("meeting_id") == self.invite["meeting_id"],
                    "This capture is already bound to a different room. Export refused.")
        return path

    def preview(self, session, **options):
        return self._preview(session, None, **options)

    def _preview(self, session, snapshot=None, **options):
        self.roster()
        session = Path(session).resolve()
        sidecar = session / SIDECAR
        require(sidecar.is_file() and not sidecar.is_symlink() and sidecar.stat().st_size <= MAX_JSON,
                "Select one completed local capture with its timestamped sidecar.")
        raw = sidecar.read_bytes()
        require(len(raw) <= MAX_JSON, "Oversized capture sidecar.")
        local = parse(raw)
        if snapshot is not None:
            atomic_bytes(snapshot / SIDECAR, raw, replace=False)
        require(isinstance(local, dict) and local.get("schema") == 1 and isinstance(local.get("tracks"), list),
                "Invalid completed capture sidecar.")
        require(local.get("meeting_room_id") in (None,self.invite["meeting_id"]), "Capture was recorded for a different meeting room.")
        capture = _id(local.get("capture_id"))
        self._check_binding(capture)
        scope = {k: bool(options.get(k, False)) for k in SCOPE}
        require(not scope["audio_anchors"] or scope["reference_anchors"], "Audio anchors require reference anchors.")
        media = []
        for track in local["tracks"]:
            if scope["audio_anchors"] or (scope["mic_audio"] and track["role"] == "mic"):
                path = track_media(session, track)
                digest = hashlib.sha256()
                size = 0
                with path.open("rb") as stream:
                    target = (snapshot / path.name).open("xb") if snapshot is not None else None
                    try:
                        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                            size += len(chunk)
                            require(size <= MAX_AUDIO_BYTES, "Audio exceeds size limit.")
                            digest.update(chunk)
                            if target is not None:
                                target.write(chunk)
                    finally:
                        if target is not None:
                            target.close()
                media.append([path.name, size, digest.hexdigest()])
        # Bind authorization to the exact capture revision, room, sealed roster,
        # chosen scope and destination device. The token itself is not a secret
        # or proof of human consent; an agent must obtain explicit consent.
        context = {"meeting":self.invite["meeting_id"],"roster":hashlib.sha256(self.sealed.read_bytes()).hexdigest(),
                   "capture":capture,"path":str(session),"sidecar":hashlib.sha256(raw).hexdigest(),
                   "scope":scope,"media":media,"recipient":self.host["participant_id"]}
        token = hashlib.sha256(canonical(context)).hexdigest()
        return {"room":self.status(),"capture_id":capture,"session":str(session),
                "started_utc_ms":local.get("started_utc_ms"),"duration_ms":local.get("duration_ms"),
                "scope":dict(mic_text=True,**scope),"track_counts":[{"role":t["role"],"segments":len(t["segments"])}
                    for t in local["tracks"]], "confirmation":token}

    def export(self, session, out, confirmation, **options):
        require(not Path(out).exists(), "Output exists; choose a new path.")
        # Snapshot exact authorized evidence in a private directory. The consent
        # token is recomputed from that snapshot, closing the preview/export race.
        with tempfile.TemporaryDirectory(prefix="mt-room-private-") as private:
            snapshot = Path(private)
            preview = self._preview(session, snapshot, **options)
            require(confirmation == preview["confirmation"], "Capture, room or scope changed; preview again and explicitly confirm.")
            binding = self._check_binding(preview["capture_id"])
            _private_dir(binding.parent)
            if not binding.exists():
                try:
                    atomic_json(binding, {"meeting_id":self.invite["meeting_id"]}, replace=False)
                except FileExistsError:
                    pass
            self._check_binding(preview["capture_id"])
            # The recipient is always the pinned organizer.
            return export_encrypted(self.invite, self.identity, snapshot, out, roster=self.roster(),
                                    recipient=self.host["participant_id"], confirm_share=True, **options)

    def merge(self, paths, out, **options):
        self._host_only()
        return merge_encrypted(self.invite, paths, out, identity=self.identity, roster=self.roster(), **options)


def add_parser(parent):
    room = parent.add_parser("room", help="Simple private room workflow (signed invitation and roster, encrypted contributions).")
    sub = room.add_subparsers(dest="room_command", required=True)
    q = sub.add_parser("create", help="Create a room and shareable signed invitation.")
    q.add_argument("--title", required=True); q.add_argument("--name", required=True); q.add_argument("--out", required=True)
    q = sub.add_parser("join", help="Join with verified organizer fingerprint; produce public member card.")
    q.add_argument("invitation"); q.add_argument("--host-fingerprint", required=True)
    q.add_argument("--name", required=True); q.add_argument("--out", required=True)
    sub.add_parser("list", help="List locally joined rooms without reading any transcripts.")
    for command in ("status", "invite", "card", "approve", "seal", "accept", "preview", "export", "merge"):
        q = sub.add_parser(command)
        q.add_argument("meeting_id")
        if command == "approve":
            q.add_argument("card"); q.add_argument("--fingerprint", required=True)
        elif command in ("seal","invite","card"):
            q.add_argument("--out", required=True)
        elif command == "accept":
            q.add_argument("roster")
        elif command in ("preview","export"):
            q.add_argument("--session", required=True)
            for key, option in (("reference_anchors","--reference-anchors"),("audio_anchors","--audio-anchors"),
                                ("system_text","--share-system-text"),("mic_audio","--share-mic-audio"),
                                ("shared_room","--shared-room")):
                q.add_argument(option,dest=key,action="store_true")
            if command == "export":
                q.add_argument("--confirm-share", required=True, help="Confirmation from preview, after direct human authorization.")
                q.add_argument("--out", required=True)
        elif command == "merge":
            q.add_argument("bundles", nargs="*"); q.add_argument("--inbox"); q.add_argument("--out-dir", required=True)
            q.add_argument("--clock-fallback",action="store_true"); q.add_argument("--audio-output",action="store_true")
    return room


def run(args, root=None):
    root = Path(root) if root is not None else local_root()
    cmd = args.room_command
    if cmd == "create":
        room = Room.create(root,args.title,args.name,args.out)
        result = room.status()
    elif cmd == "join":
        room = Room.join(root,args.invitation,args.host_fingerprint,args.name,args.out)
        result = room.status()
    elif cmd == "list":
        result = []
        if root.is_dir():
            for path in sorted(root.iterdir()):
                if HEX32.fullmatch(path.name) and path.is_dir() and not path.is_symlink():
                    result.append(Room(root,path.name).status())
    else:
        room = Room(root,args.meeting_id)
        if cmd == "status":
            result = room.status()
        elif cmd in ("invite","card"):
            if cmd == "invite":
                room._host_only()
            atomic_json(args.out,room.invitation if cmd == "invite" else room.member,replace=False)
            result = room.status()
        elif cmd == "approve":
            room.approve(args.card,args.fingerprint); result = room.status()
        elif cmd == "seal":
            room.seal(args.out); result = room.status()
        elif cmd == "accept":
            room.accept(args.roster); result = room.status()
        elif cmd in ("preview","export"):
            options = {k:getattr(args,k) for k in SCOPE}
            if cmd == "preview":
                result = room.preview(args.session,**options)
            else:
                room.export(args.session,args.out,args.confirm_share,**options)
                result = {"encrypted_contribution":args.out,"recipient":room.host["name"],
                          "fingerprint":room.host["participant_id"],"app_network_upload":False}
        else:
            paths = list(args.bundles)
            if args.inbox:
                inbox = Path(args.inbox)
                require(inbox.is_dir(), "Inbox is not a directory.")
                paths.extend(str(p) for p in sorted(inbox.glob("*.mtc")) if p.is_file() and not p.is_symlink())
            report = room.merge(paths,args.out_dir,clock_fallback=args.clock_fallback,audio_output=args.audio_output)
            result = {"output":args.out_dir,"lanes":len(report["lanes"]),"missing":len(report["missing_participants"])}
    print(json.dumps(result,ensure_ascii=False,indent=2))
    return 0
