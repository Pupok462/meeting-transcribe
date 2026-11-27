"""Recipient-bound encrypted contributions. No discovery or network transport.

The signed ZIP is an internal format only. Public CLI exports authenticated
ciphertext; private temporary archives are removed on success and failure.
"""
from __future__ import annotations

import hashlib
import os
import secrets
import tempfile
from pathlib import Path

from collab_bundle import (
    MAX_AUDIO_BYTES, MAX_JSON, MAX_MANIFEST, _export_signed_archive,
    load_identity, read_bundle, read_json, require, unb64, validate_member,
)

MAGIC = b"MTC-ENC-1\x00"
HEADER_SIZE = len(MAGIC) + 32 + 12
TAG_SIZE = 16
MAX_ARCHIVE = MAX_AUDIO_BYTES + MAX_JSON + MAX_MANIFEST
BLOCK = 1024 * 1024


def _crypto():
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.kdf.hkdf import HKDF
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes
    return X25519PrivateKey, X25519PublicKey, hashes, serialization, HKDF, Cipher, algorithms, modes


def _member(invite, identity, roster):
    member, _ = load_identity(identity, invite)
    require(roster is not None and roster.get(member["participant_id"]) == member,
            "Your identity must match an out-of-band verified roster member.")
    return member


def recipient_card(invite, identity, roster, recipient):
    _member(invite, identity, roster)
    require(isinstance(recipient, str) and recipient in roster,
            "Recipient must be the exact fingerprint of a verified roster member.")
    card = validate_member(roster[recipient], invite)
    require(card["participant_id"] == recipient, "Recipient fingerprint does not match roster card.")
    return card


def _context(invite, recipient, header):
    return b"meeting-transcribe/encrypted-contribution/v1\x00" + bytes.fromhex(invite["meeting_id"]) + bytes.fromhex(recipient["participant_id"]) + header


def _key(shared, context):
    _, _, hashes, _, HKDF, *_ = _crypto()
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=hashlib.sha256(context).digest(),
                info=b"meeting-transcribe AES-256-GCM v1").derive(shared)


def _encrypt(archive, output, invite, recipient):
    Private, Public, _, ser, _, Cipher, algorithms, modes = _crypto()
    ephemeral = Private.generate()
    public = ephemeral.public_key().public_bytes(ser.Encoding.Raw, ser.PublicFormat.Raw)
    nonce = secrets.token_bytes(12)
    header = MAGIC + public + nonce
    context = _context(invite, recipient, header)
    key = _key(ephemeral.exchange(Public.from_public_bytes(unb64(recipient["encryption_key"], 32))), context)
    enc = Cipher(algorithms.AES(key), modes.GCM(nonce)).encryptor()
    enc.authenticate_additional_data(context)
    with Path(archive).open("rb") as src, Path(output).open("wb") as dst:
        dst.write(header)
        for chunk in iter(lambda: src.read(BLOCK), b""):
            dst.write(enc.update(chunk))
        dst.write(enc.finalize())
        dst.write(enc.tag)


def export_encrypted(invite, identity, session, out, *, roster, recipient, confirm_share=False, **options):
    require(confirm_share is True, "Explicit confirmation is required for this capture, scope and recipient fingerprint.")
    card = recipient_card(invite, identity, roster, recipient)
    out = Path(out)
    require(not out.exists(), "Output exists; choose a new filename.")
    out.parent.mkdir(parents=True, exist_ok=True)
    # Never create plaintext in the selected (possibly shared) output folder.
    with tempfile.TemporaryDirectory(prefix="mt-private-") as private:
        archive = Path(private) / "inner.zip"
        _export_signed_archive(invite, identity, session, archive, recipient=recipient,
                               confirm_share=True, **options)
        fd, temp = tempfile.mkstemp(prefix=".mt-encrypted-", dir=out.parent)
        os.close(fd)
        try:
            _encrypt(archive, temp, invite, card)
            os.link(temp, out)
        finally:
            Path(temp).unlink(missing_ok=True)
    return card


def decrypt_encrypted(path, destination, invite, identity, roster):
    """Authenticate the entire envelope before parsing or exposing plaintext."""
    from cryptography.exceptions import InvalidTag
    Private, Public, _, ser, _, Cipher, algorithms, modes = _crypto()
    recipient = _member(invite, identity, roster)
    private = read_json(identity, MAX_MANIFEST)
    key = Private.from_private_bytes(unb64(private.get("encryption_private_key"), 32))
    require(key.public_key().public_bytes(ser.Encoding.Raw, ser.PublicFormat.Raw) ==
            unb64(recipient["encryption_key"], 32), "Encryption private key does not match roster.")
    path, destination = Path(path), Path(destination)
    require(not destination.exists(), "Private destination already exists.")
    try:
        with path.open("rb") as src:
            size = os.fstat(src.fileno()).st_size
            require(HEADER_SIZE + TAG_SIZE < size <= MAX_ARCHIVE + HEADER_SIZE + TAG_SIZE,
                    "Invalid encrypted contribution size.")
            header = src.read(HEADER_SIZE)
            require(header.startswith(MAGIC), "Encrypted contribution required; plaintext archives are not accepted.")
            src.seek(-TAG_SIZE, os.SEEK_END)
            tag = src.read(TAG_SIZE)
            src.seek(HEADER_SIZE)
            context = _context(invite, recipient, header)
            shared = key.exchange(Public.from_public_bytes(header[len(MAGIC):len(MAGIC)+32]))
            dec = Cipher(algorithms.AES(_key(shared, context)), modes.GCM(header[-12:], tag)).decryptor()
            dec.authenticate_additional_data(context)
            remaining = size - HEADER_SIZE - TAG_SIZE
            with destination.open("xb") as dst:
                while remaining:
                    chunk = src.read(min(BLOCK, remaining))
                    require(bool(chunk), "Truncated encrypted contribution.")
                    dst.write(dec.update(chunk))
                    remaining -= len(chunk)
                dst.write(dec.finalize())
        bundle = read_bundle(destination, invite, roster)
        require(bundle.manifest["consent"]["recipient"] == recipient["participant_id"],
                "Signed recipient does not match your verified identity.")
        return bundle
    except InvalidTag as exc:
        destination.unlink(missing_ok=True)
        raise ValueError("Cannot authenticate contribution: wrong recipient/meeting or damaged ciphertext.") from exc
    except BaseException:
        destination.unlink(missing_ok=True)
        raise


def merge_encrypted(invite, paths, out, *, identity, roster, **options):
    from collab import merge, MAX_BUNDLES
    require(1 <= len(paths) <= MAX_BUNDLES, "Supply 1–32 encrypted contributions.")
    _member(invite, identity, roster)
    with tempfile.TemporaryDirectory(prefix="mt-private-") as private:
        archives = []
        for i, path in enumerate(sorted(set(map(str, paths)))):
            archive = Path(private) / f"{i}.zip"
            decrypt_encrypted(path, archive, invite, identity, roster)
            archives.append(archive)
        return merge(invite, archives, out, roster=roster, **options)
