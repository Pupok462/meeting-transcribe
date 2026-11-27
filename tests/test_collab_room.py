"""Synthetic room lifecycle and privacy tests. No microphone or network."""
import argparse
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from collab_room import Room, add_parser, run
from collab_sidecar import atomic_json, from_rows, write_session, SIDECAR
from collab_secure import decrypt_encrypted, MAGIC

HAVE_CRYPTO = importlib.util.find_spec("cryptography") is not None


@unittest.skipUnless(HAVE_CRYPTO, "cryptography not installed")
class RoomTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.base = Path(self.temp.name)
        self.host_root = self.base / "host-local"
        self.alice_root = self.base / "alice-local"
        self.eve_root = self.base / "eve-local"
        self.host_invite = self.base / "invite.json"
        self.host = Room.create(self.host_root, "Synthetic design review", "Host", self.host_invite)
        self.host_id = self.host.host["participant_id"]
        self.alice_card = self.base / "alice.member.json"
        self.alice = Room.join(self.alice_root, self.host_invite, self.host_id, "Alice", self.alice_card)
        self.mid = self.host.invite["meeting_id"]
        self.roster = self.base / "roster.json"

    def tearDown(self):
        self.temp.cleanup()

    def seal(self):
        self.host.approve(self.alice_card,self.alice.member["participant_id"])
        self.host.seal(self.roster)
        self.alice.accept(self.roster)

    def session(self, name="capture", capture="a"*32, text="Synthetic private utterance"):
        session = self.base / name
        session.mkdir()
        tracks=[from_rows("mic",session/"me.wav",[(0,1,None,text)],duration=2),
                from_rows("system",session/"them.wav",[(1,2,None,"REMOTE PRIVATE WORDS")],duration=2)]
        write_session(session,tracks,"synthetic","en",{"capture_id":capture,"started_utc":"2026-01-01T00:00:00Z"})
        return session

    def test_room_end_to_end_and_only_host_can_decrypt(self):
        self.seal()
        session = self.session()
        info = self.alice.preview(session)
        self.assertEqual(info["room"]["organizer"]["fingerprint"],self.host_id)
        self.assertEqual(len(info["room"]["members"]),2)
        self.assertNotIn("Synthetic private utterance",json.dumps(info))
        self.assertNotIn("REMOTE PRIVATE WORDS",json.dumps(info))
        package = self.base/"alice.mtc"
        self.alice.export(session,package,info["confirmation"])
        self.assertTrue(package.read_bytes().startswith(MAGIC))
        self.assertNotIn(b"Synthetic private utterance",package.read_bytes())
        with self.assertRaises(ValueError):
            decrypt_encrypted(package,self.base/"denied.zip",self.alice.invite,self.alice.identity,self.alice.roster())
        self.assertFalse((self.base/"denied.zip").exists())
        with self.assertRaises(ValueError):
            self.alice.merge([package],self.base/"unauthorized")
        report = self.host.merge([package],self.base/"merged")
        self.assertEqual(report["missing_participants"][0]["name"],"Host")
        lines=(self.base/"merged"/"timeline.jsonl").read_text()
        self.assertIn("Synthetic private utterance",lines)
        self.assertNotIn("REMOTE PRIVATE WORDS",lines)
        self.assertNotIn("private_key",self.host_invite.read_text())
        self.assertNotIn("private_key",self.alice_card.read_text())
        self.assertNotIn("private_key",self.roster.read_text())

    def test_wrong_fingerprint_tamper_and_duplicate_join(self):
        with self.assertRaisesRegex(ValueError,"fingerprint"):
            Room.join(self.eve_root,self.host_invite,"f"*32,"Eve",self.base/"eve.json")
        self.assertFalse(self.eve_root.exists())
        invite=json.loads(self.host_invite.read_text()); invite["invite"]["title"]="Changed"
        tampered=self.base/"bad-invite.json";atomic_json(tampered,invite)
        with self.assertRaisesRegex(ValueError,"signature"):
            Room.join(self.eve_root,tampered,self.host_id,"Eve",self.base/"eve.json")
        with self.assertRaises(ValueError):
            Room.join(self.alice_root,self.host_invite,self.host_id,"Other",self.base/"duplicate.json")
        with self.assertRaisesRegex(ValueError,"fingerprint"):
            self.host.approve(self.alice_card,"f"*32)

    def test_unadmitted_participant_cannot_export_and_roster_is_immutable(self):
        eve_card=self.base/"eve.member.json"
        eve=Room.join(self.eve_root,self.host_invite,self.host_id,"Eve",eve_card)
        session=self.session()
        with self.assertRaises(ValueError):self.alice.preview(session)
        self.seal()
        with self.assertRaisesRegex(ValueError,"not admitted"):eve.accept(self.roster)
        with self.assertRaises(ValueError):eve.preview(session)
        with self.assertRaisesRegex(ValueError,"sealed"):self.host.approve(eve_card,eve.member["participant_id"])
        changed=json.loads(self.roster.read_text());changed["roster"]["members"][0]["name"]="Random"
        bad=self.base/"changed.json";atomic_json(bad,changed)
        with self.assertRaisesRegex(ValueError,"signature"):self.alice.accept(bad)

    def test_consent_token_changes_with_scope_capture_revision_and_room(self):
        self.seal(); session=self.session()
        preview=self.alice.preview(session);package=self.base/"alice.mtc"
        with self.assertRaisesRegex(ValueError,"changed"):
            self.alice.export(session,package,preview["confirmation"],system_text=True)
        self.assertFalse(package.exists())
        sidecar=json.loads((session/SIDECAR).read_text())
        sidecar["tracks"][0]["segments"][0]["text"]="New revision"
        atomic_json(session/SIDECAR,sidecar)
        with self.assertRaisesRegex(ValueError,"changed"):self.alice.export(session,package,preview["confirmation"])
        self.assertFalse(package.exists())
        fresh=self.alice.preview(session)
        self.alice.export(session,package,fresh["confirmation"])
        # Same capture cannot accidentally be exported to another room.
        other=Room.create(self.alice_root,"Unrelated call","Alice",self.base/"other-invite.json")
        other.seal(self.base/"other-roster.json")
        with self.assertRaisesRegex(ValueError,"different room"):other.preview(session)

    def test_recorded_room_binding_rejects_unrelated_room(self):
        self.seal();session=self.session()
        sidecar=json.loads((session/SIDECAR).read_text())
        sidecar["meeting_room_id"]="f"*32
        atomic_json(session/SIDECAR,sidecar)
        with self.assertRaisesRegex(ValueError,"different meeting room"):
            self.alice.preview(session)
        sidecar["meeting_room_id"]=self.mid
        atomic_json(session/SIDECAR,sidecar)
        self.assertEqual(self.alice.preview(session)["capture_id"],"a"*32)

    def test_audio_bytes_bound_to_preview(self):
        import wave
        self.seal();session=self.session()
        audio=session/"me.wav"
        def write(samples):
            with wave.open(str(audio),"wb") as w:
                w.setnchannels(1);w.setsampwidth(2);w.setframerate(8000);w.writeframes(samples*8000)
        write(b"\0\0")
        preview=self.alice.preview(session,mic_audio=True)
        write(b"\1\0")
        with self.assertRaisesRegex(ValueError,"changed"):
            self.alice.export(session,self.base/"audio.mtc",preview["confirmation"],mic_audio=True)

    def test_cli_rooms_status_and_recover_artifacts(self):
        parser=argparse.ArgumentParser();sub=parser.add_subparsers(dest="cmd");add_parser(sub)
        with patch("builtins.print") as output:
            self.assertEqual(run(parser.parse_args(["room","list"]),self.alice_root),0)
            value=json.loads(output.call_args.args[0])
            self.assertEqual(value[0]["meeting_id"],self.mid)
            self.assertFalse(value[0]["auto_upload"])
        path=self.base/"recovered-card.json"
        run(parser.parse_args(["room","card",self.mid,"--out",str(path)]),self.alice_root)
        self.assertEqual(json.loads(path.read_text()),self.alice.member)


if __name__ == "__main__":
    unittest.main()
