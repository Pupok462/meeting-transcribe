"""Synthetic end-to-end collaboration tests. No microphones or network."""
import json
import math
import os
import shutil
import tempfile
import unittest
import wave
import zipfile
from pathlib import Path
from unittest.mock import patch
import importlib.util

from collab import merge, load_bundles
from collab_align import fit_points, solve, pair_fit, matched
from collab_bundle import (create_invite, create_identity, make_roster, _export_signed_archive,
                           read_bundle, prepare_payload)
from collab_sidecar import atomic_json, from_rows, write_session, SIDECAR
from collab_audio import landmarks
from collab_secure import export_encrypted, decrypt_encrypted, merge_encrypted, MAGIC
from collab_merge import merge_rows

HAVE_CRYPTO=importlib.util.find_spec("cryptography") is not None
HAVE_NUMPY=importlib.util.find_spec("numpy") is not None


def pcm(path, rate=8000, samples=32000, amplitude=1000):
    import struct
    with wave.open(str(path),"wb") as w:
        w.setnchannels(1);w.setsampwidth(2);w.setframerate(rate)
        w.writeframes(struct.pack("<"+"h"*samples,*([amplitude]*samples)))


class AlignmentTests(unittest.TestCase):
    def test_robust_offset_and_drift_with_outliers(self):
        true_rate=1.002
        points=[(x,round(true_rate*x+3400+(i%3-1)*25)) for i,x in enumerate(range(0,240000,7000))]
        points += [(x, 210000-x) for x in range(0,60000,3000)]
        fit=fit_points(points,"audio")
        self.assertIsNotNone(fit)
        self.assertAlmostEqual(fit.rate,true_rate,delta=.0008)
        self.assertAlmostEqual(fit.offset_ms,3400,delta=120)
        self.assertGreaterEqual(fit.support,30)

    def test_single_phrase_not_enough(self):
        self.assertIsNone(fit_points([(x,x+100) for x in range(0,1900,100)],"text"))
        self.assertIsNone(fit_points([(x,x+100) for x in range(0,1900,100)],"audio"))

    def test_manual_single_anchor_offsets_only(self):
        f=fit_points([(1000,3500)],manual=True)
        self.assertEqual(f.rate,1)
        self.assertEqual(f.offset_ms,2500)

    def test_repeated_tokens_not_used(self):
        self.assertEqual(matched([["a",1000],["a",5000],["b",2000]],[["a",2000],["b",500]]),[(500,2000)])

    @unittest.skipUnless(HAVE_NUMPY,"numpy not installed")
    def test_acoustic_fingerprints_gain_and_delay(self):
        import numpy as np
        rng=np.random.default_rng(39);sr=8000
        # Varying tonal bursts and harmonics approximate speech formants; no real voice.
        signal=np.zeros(sr*30,dtype=np.float32)
        for i in range(100):
            start=i*sr*0.29
            length=int(sr*rng.uniform(.12,.25))
            at=int(start)
            t=np.arange(length)/sr
            f1=int(rng.integers(180,1000));f2=int(rng.integers(900,2900))
            block=(np.sin(2*np.pi*f1*t)+.7*np.sin(2*np.pi*f2*t))*np.hanning(length)*7000
            signal[at:at+length]+=block
        shifted=np.concatenate([np.zeros(sr),signal*.72+rng.normal(0,25,len(signal))])
        def write(path,data):
            with wave.open(str(path),"wb") as w:
                w.setnchannels(1);w.setsampwidth(2);w.setframerate(sr)
                w.writeframes(np.clip(data,-32768,32767).astype("<i2").tobytes())
        with tempfile.TemporaryDirectory() as d:
            a,b=Path(d)/"a.wav",Path(d)/"b.wav"
            write(a,signal);write(b,shifted)
            left=landmarks(a,b"synthetic-key");right=landmarks(b,b"synthetic-key")
            f=fit_points(matched(left,right),"audio")
            self.assertIsNotNone(f)
            self.assertAlmostEqual(f.offset_ms,-1000,delta=220)


@unittest.skipUnless(HAVE_CRYPTO,"cryptography not installed")
class CollaborationTests(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.root=Path(self.tmp.name);self.inv=create_invite("Synthetic meeting")
        self.participants={}
    def tearDown(self): self.tmp.cleanup()
    def identity(self,name):
        private,public=create_identity(self.inv,name)
        path=self.root/f"{name}.identity.json";atomic_json(path,private)
        self.participants[name]=(path,public)
        return path,public
    def session(self,name,mics,systems=(),capture=None,raw=False,utc=None):
        session=self.root/f"session-{name}";session.mkdir()
        if raw:pcm(session/"me.wav")
        def rows(parts):
            return [(a/1000,b/1000,None,text) for a,b,text in parts]
        tracks=[from_rows("mic",session/"me.wav",rows(mics),0,max(4 if raw else 1,max((b for a,b,t in mics),default=0)/1000))]
        if systems:
            tracks.append(from_rows("system",session/"them.wav",rows(systems),0,max(b for a,b,t in systems)/1000))
        meta={"capture_id":capture or (f"{len(list(self.root.glob('session-*'))):032x}"),"started_utc":utc}
        write_session(session,tracks,"synthetic","en",meta)
        return session
    def bundle(self,name,session,**kwargs):
        out=self.root/f"{name}-{session.name}.mtc"
        _export_signed_archive(self.inv,self.participants[name][0],session,out,
                      recipient="Consenting synthetic group",confirm_share=True,**kwargs)
        return out
    def roster(self):
        return {p["participant_id"]:p for _,p in self.participants.values()}

    def test_privacy_default_no_remote_text_no_audio(self):
        self.identity("Alice")
        s=self.session("a",[(1000,2000,"My own utterance")],[(2000,4000,"PRIVATE remote reference")],raw=True)
        p=self.bundle("Alice",s)
        with zipfile.ZipFile(p) as z:
            self.assertEqual(set(z.namelist()),{"manifest.json","payload.json"})
            content=z.read("payload.json").decode()
            self.assertNotIn("PRIVATE remote reference",content)
            self.assertNotIn("me.wav",content)
        b=read_bundle(p,self.inv,self.roster())
        self.assertEqual([t["role"] for t in b.payload["tracks"]],["mic"])

    def test_export_requires_consent(self):
        self.identity("Alice");s=self.session("a",[(0,1000,"Test")])
        p=self.root/"no.mtc"
        with self.assertRaises(ValueError):
            _export_signed_archive(self.inv,self.participants["Alice"][0],s,p,recipient="Test")
        self.assertFalse(p.exists())

    def test_three_participants_drift_overlap_and_system_dedup(self):
        texts=[
            "We should use a deterministic identity for each independent contribution",
            "The synchronization graph can recover a reliable affine clock transformation",
            "The deployment must preserve each participant microphone observation separately",
            "This is a unique phrase for alignment of the second participant",
            "The repository will publish explicit documentation and tested source code",
            "Our integration tests should cover independent drift and late join events",
            "The microphone input of an absent participant remains entirely unidentified",
            "We can attach each repeated system observation to its original utterance",
            "The timestamp should never be confused with absolute wall clock seconds",
        ]
        speech=[]
        for i,text in enumerate(texts):
            a=10_000+i*22_000;speech.append((i%3,a,a+5000,text))
        speech += [(0,215000,217000,"Yes"),(1,215500,217500,"Yes")]
        clocks=[(1,0),(1.001,2800),(.9993,-1800)]
        paths=[]
        for i,name in enumerate(["Alice","Bob","Carol"]):
            self.identity(name);rate,offset=clocks[i]
            local=lambda t:round((t-offset)/rate)
            mic=[(local(a),local(b),text) for who,a,b,text in speech if who==i]
            system=[(local(a+200),local(b+200),text) for who,a,b,text in speech if who!=i]
            s=self.session(name,mic,system)
            paths.append(self.bundle(name,s,reference_anchors=True,system_text=True))
        out=self.root/"merged";report=merge(self.inv,paths,out,roster=self.roster())
        self.assertEqual(len(report["lanes"]),1)
        rows=[json.loads(x) for x in (out/"timeline.jsonl").read_text().splitlines()]
        mic=[r for r in rows if r["role"]=="mic"]
        self.assertEqual(len(mic),len(speech))
        self.assertEqual(len([r for r in mic if r["text"]=="Yes"]),2)
        self.assertTrue(all(r["overlaps"] for r in mic if r["text"]=="Yes"))
        self.assertGreaterEqual(report["statistics"]["linked_system_copies"],12)
        self.assertLess(report["statistics"]["unattributed_system_rows"],6)
        for i,text in enumerate(texts):
            row=next(r for r in mic if r["text"]==text)
            self.assertEqual(row["speaker"],["Alice","Bob","Carol"][i%3])
        # Reference normalization may shift every timestamp by a constant;
        # compare relative timing across the nine known utterances.
        actual=[next(r["start_ms"] for r in mic if r["text"]==text) for text in texts]
        expected=[10_000+i*22_000 for i in range(9)]
        errors=[abs((a-actual[0])-(b-expected[0])) for a,b in zip(actual,expected)]
        self.assertLess(sum(errors)/len(errors),800)
        print(f"synthetic 3-device benchmark: attribution {len(speech)}/{len(speech)} device rows; mean relative timing error {sum(errors)/len(errors):.1f} ms")
        # Deterministic output under reordering.
        out2=self.root/"merged2";merge(self.inv,list(reversed(paths)),out2,roster=self.roster())
        self.assertEqual((out/"timeline.jsonl").read_bytes(),(out2/"timeline.jsonl").read_bytes())
        self.assertEqual((out/"report.json").read_bytes(),(out2/"report.json").read_bytes())

    def test_late_rejoin_distinct_epochs(self):
        self.identity("Alice"); self.identity("Bob")
        alice=[]; bob1=[]; bob2=[]; sys_a=[]; sys_b1=[]; sys_b2=[]
        for i in range(8):
            base=10000+i*16000
            # Unique phrases, separated in time; capture 2 starts at global 65s.
            ta=f"Alpha section number {i} documents another unique design decision"
            tb=f"Beta section number {i} says something different about the migration"
            alice.append((base,base+4200,ta));sys_a.append((base+5700,base+9900,tb))
            if i<4:
                bob1.append((base+5500-1500,base+9700-1500,tb))
                sys_b1.append((base+200-1500,base+4400-1500,ta))
            else:
                bob2.append((base+5500-65000,base+9700-65000,tb))
                sys_b2.append((base+200-65000,base+4400-65000,ta))
        a=self.bundle("Alice",self.session("a",alice,sys_a),reference_anchors=True)
        b1=self.bundle("Bob",self.session("b1",bob1,sys_b1),reference_anchors=True)
        b2=self.bundle("Bob",self.session("b2",bob2,sys_b2),reference_anchors=True)
        out=self.root/"rejoin";rep=merge(self.inv,[a,b1,b2],out,roster=self.roster())
        self.assertEqual(len(rep["lanes"]),1)
        self.assertEqual(len(rep["contributions"]),3)
        rows=[json.loads(r) for r in (out/"timeline.jsonl").read_text().splitlines()]
        self.assertEqual(len(rows),16)
        records={r["text"]:r for r in rows}
        self.assertAlmostEqual(records[bob2[0][2]]["start_ms"]-records[bob1[0][2]]["start_ms"],64000,delta=1200)

    def test_cli_preview_and_merge(self):
        import subprocess,sys
        self.identity("Alice")
        path=self.session("a",[(100,1500,"Synthetic record")])
        invite=self.root/"invite.json";atomic_json(invite,self.inv)
        roster=self.root/"roster.json";atomic_json(roster,make_roster(self.inv,[self.participants["Alice"][1]]))
        cli=Path(__file__).resolve().parents[1]/"collab.py"
        common=[sys.executable,str(cli),"export",str(invite),"--identity",str(self.participants["Alice"][0]),"--session",str(path),"--recipient",self.participants["Alice"][1]["participant_id"],"--roster",str(roster)]
        preview=subprocess.run(common+["--preview"],capture_output=True,text=True,check=True)
        self.assertEqual(json.loads(preview.stdout)["scope"]["mic_text"],True)
        self.assertFalse(any(self.root.glob("*.mtc")))
        package=self.root/"cli.mtc"
        subprocess.run(common+["--confirm-share","--out",str(package)],capture_output=True,check=True)
        result=self.root/"cli-result"
        subprocess.run([sys.executable,str(cli),"merge",str(invite),str(package),"--roster",str(roster),"--identity",str(self.participants["Alice"][0]),"--out-dir",str(result)],capture_output=True,check=True)
        self.assertTrue((result/"timeline.jsonl").is_file())

    def test_encrypted_export_recipient_only(self):
        alice, _ = self.identity("Alice")
        bob, bob_card = self.identity("Bob")
        eve, eve_card = self.identity("Eve")
        session = self.session("secure", [(0, 1000, "SYNTHETIC PRIVATE OWN WORDS")],
                               [(2000, 3000, "SYNTHETIC PRIVATE REMOTE WORDS")], raw=True)
        roster = self.roster()
        out = self.root / "shared" / "encrypted.mtc"
        export_encrypted(self.inv, alice, session, out, roster=roster,
                         recipient=bob_card["participant_id"], confirm_share=True, mic_audio=True)
        encrypted = out.read_bytes()
        self.assertTrue(encrypted.startswith(MAGIC))
        self.assertFalse(zipfile.is_zipfile(out))
        self.assertNotIn(b"SYNTHETIC PRIVATE", encrypted)
        self.assertEqual(list(out.parent.iterdir()), [out])
        archive = self.root / "decoded.zip"
        for identity in (alice, eve):
            with self.assertRaises(ValueError):
                decrypt_encrypted(out, archive, self.inv, identity, roster)
            self.assertFalse(archive.exists())
        bundle = decrypt_encrypted(out, archive, self.inv, bob, roster)
        self.assertEqual(bundle.manifest["consent"]["recipient"], bob_card["participant_id"])
        self.assertTrue(bundle.manifest["scope"]["mic_audio"])
        self.assertEqual([t["role"] for t in bundle.payload["tracks"]], ["mic"])
        self.assertEqual(bundle.payload["tracks"][0]["segments"][0]["text"], "SYNTHETIC PRIVATE OWN WORDS")
        # Authenticated decryption must fail without leaving plaintext behind.
        changed = self.root / "changed.mtc"
        altered = bytearray(encrypted); altered[len(altered)//2] ^= 1
        changed.write_bytes(altered)
        bad = self.root / "bad.zip"
        with self.assertRaises(ValueError):
            decrypt_encrypted(changed, bad, self.inv, bob, roster)
        self.assertFalse(bad.exists())
        with self.assertRaises(ValueError):
            decrypt_encrypted(archive, bad, self.inv, bob, roster)
        self.assertFalse(bad.exists())
        with self.assertRaises(ValueError):
            decrypt_encrypted(out,bad,create_invite("Unrelated"),bob,roster)
        self.assertFalse(bad.exists())
        # The intended receiver can merge audio; even a pinned third peer cannot.
        if HAVE_NUMPY:
            report = merge_encrypted(self.inv, [out], self.root/"approved", identity=bob, roster=roster, audio_output=True)
            self.assertTrue(report["audio"])
        with self.assertRaises(ValueError):
            merge_encrypted(self.inv, [out], self.root/"denied", identity=eve, roster=roster)
        self.assertFalse((self.root/"denied").exists())

    def test_encrypted_export_requires_bound_verified_recipient_and_consent(self):
        alice, alice_card = self.identity("Alice")
        bob, bob_card = self.identity("Bob")
        session = self.session("secure", [(0,1000,"Synthetic secret")])
        out = self.root/"not-created.mtc"
        verified = {alice_card["participant_id"]:alice_card}
        for roster, recipient, consent in (
            (verified,bob_card["participant_id"],True),
            (self.roster(),"Bob",True),
            (self.roster(),bob_card["participant_id"],False),
            ({bob_card["participant_id"]:bob_card},bob_card["participant_id"],True),
        ):
            with self.assertRaises(ValueError):
                export_encrypted(self.inv,alice,session,out,roster=roster,recipient=recipient,confirm_share=consent)
            self.assertFalse(out.exists())
        # Changing the encryption key invalidates the verified member fingerprint.
        from collab_bundle import validate_member
        changed = dict(bob_card, encryption_key=alice_card["encryption_key"])
        with self.assertRaises(ValueError):
            validate_member(changed,self.inv)

    def test_unknown_and_shared_room(self):
        self.identity("Alice");self.identity("Bob");self.identity("Missing")
        a=self.bundle("Alice",self.session("a",[(1000,4000,"This microphone has multiple people inside the room")],[(5000,8000,"Someone absent gave us the final answer")]),system_text=True,shared_room=True)
        b=self.bundle("Bob",self.session("b",[(0,1000,"Yes")]))
        result=self.root/"out";rep=merge(self.inv,[a,b],result,roster=self.roster())
        self.assertEqual(len(rep["lanes"]),2)
        self.assertEqual(rep["missing_participants"][0]["name"],"Missing")
        rows=[json.loads(x) for x in (result/"timeline.jsonl").read_text().splitlines()]
        self.assertTrue(any(r["attribution"]=="shared-microphone" and r["participant_id"] is None for r in rows))
        self.assertTrue(any(r["speaker"]=="Unknown remote" for r in rows))

    def test_clock_fallback_only_explicit(self):
        self.identity("Alice");self.identity("Bob")
        a=self.bundle("Alice",self.session("a",[(1000,2000,"Yes")],utc="2026-01-01T00:00:00Z"))
        b=self.bundle("Bob",self.session("b",[(1000,2000,"Yes")],utc="2026-01-01T00:00:01Z"))
        bundles=load_bundles([a,b],self.inv,self.roster())
        self.assertEqual(len(solve(bundles)[1]),2)
        alignment,lanes,_,_=solve(bundles,clock_fallback=True)
        self.assertEqual(len(lanes),1)
        self.assertTrue(any(a["status"]=="approximate" for a in alignment.values()))

    def test_signature_tamper_and_wrong_meeting(self):
        self.identity("Alice");s=self.session("a",[(0,1000,"Private words")]);good=self.bundle("Alice",s)
        with self.assertRaises(ValueError):read_bundle(good,create_invite("Other"),allow_unpinned=True)
        bad=self.root/"bad.mtc"
        with zipfile.ZipFile(good) as source,zipfile.ZipFile(bad,"w") as dest:
            dest.writestr("manifest.json",source.read("manifest.json"))
            changed=json.loads(source.read("payload.json"));changed["tracks"][0]["segments"][0]["text"]="Changed"
            dest.writestr("payload.json",json.dumps(changed))
        with self.assertRaises(ValueError):read_bundle(bad,self.inv,self.roster())
        bad_signed=self.root/"bad-signed.mtc"
        with zipfile.ZipFile(good) as source,zipfile.ZipFile(bad_signed,"w") as dest:
            changed=json.loads(source.read("manifest.json")); changed["member"]["name"]="Impostor"
            dest.writestr("manifest.json",json.dumps(changed))
            dest.writestr("payload.json",source.read("payload.json"))
        with self.assertRaisesRegex(ValueError,"signature"):read_bundle(bad_signed,self.inv,allow_unpinned=True)
        bad2=self.root/"bad2.mtc"
        with zipfile.ZipFile(good) as source,zipfile.ZipFile(bad2,"w") as dest:
            for n in source.namelist():dest.writestr(n,source.read(n))
            dest.writestr("../escape","bad")
        with self.assertRaises(ValueError):read_bundle(bad2,self.inv,self.roster())

    def test_idempotent_duplicates_and_conflicting_revision(self):
        self.identity("Alice");s=self.session("a",[(0,1000,"Test")]);a=self.bundle("Alice",s)
        duplicate=self.root/"copy.mtc";shutil.copy(a,duplicate)
        self.assertEqual(len(load_bundles([a,duplicate],self.inv,self.roster())),1)
        local=json.loads((s/SIDECAR).read_text());local["tracks"][0]["segments"][0]["text"]="New version"
        atomic_json(s/SIDECAR,local)
        revision=self.root/"revision.mtc"
        _export_signed_archive(self.inv,self.participants["Alice"][0],s,revision,recipient="Synthetic",confirm_share=True)
        with self.assertRaises(ValueError):load_bundles([a,revision],self.inv,self.roster())

    @unittest.skipUnless(HAVE_NUMPY,"numpy not installed")
    def test_manual_audio_alignment(self):
        self.identity("Alice");self.identity("Bob")
        a=self.bundle("Alice",self.session("a",[(0,1000,"Alice")],raw=True),mic_audio=True)
        b=self.bundle("Bob",self.session("b",[(0,1000,"Bob")],raw=True),mic_audio=True)
        aa,bb=read_bundle(a,self.inv,self.roster()),read_bundle(b,self.inv,self.roster())
        marks=[{"left_epoch":aa.key,"left_ms":1000,"right_epoch":bb.key,"right_ms":0}]
        out=self.root/"audio-result";rep=merge(self.inv,[a,b],out,roster=self.roster(),manual_edges=marks,audio_output=True)
        self.assertEqual(len(rep["audio"]),1)
        audio=rep["audio"][0];folder=out/audio["directory"]
        files={x["speaker"]:x for x in audio["stems"]}
        with wave.open(str(folder/files["Bob"]["file"]),"rb") as w:
            self.assertEqual(w.getframerate(),16000);self.assertEqual(w.getnframes(),80000)
            self.assertEqual(w.readframes(16000),b"\0\0"*16000)
        self.assertTrue((folder/"mix.wav").is_file())

if __name__=="__main__":unittest.main()
