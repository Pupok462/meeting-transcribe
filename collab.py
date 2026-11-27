#!/usr/bin/env python3
"""Decentralized, file-based collaboration; no accounts, server or uploads."""
from __future__ import annotations
import argparse
import json
import os
import shutil
import sys
import tempfile
import zipfile
from pathlib import Path

from collab_bundle import (create_invite, create_identity, make_roster,
                           read_json, validate_invite, load_roster, read_bundle,
                           require, MAX_JSON)
from collab_secure import export_encrypted, decrypt_encrypted, merge_encrypted, recipient_card
from collab_align import solve
from collab_merge import merge_rows, write_results
from collab_audio import render_lane
from collab_sidecar import atomic_json, canonical

MAX_BUNDLES=32


def invitation(path): return validate_invite(read_json(path,64*1024))


def inspect(bundle):
    return {"meeting_id":bundle.manifest["meeting_id"],"epoch":bundle.key,
            "participant":bundle.member["name"],"participant_id":bundle.member["participant_id"],
            "public_key":bundle.member["public_key"],"duration_ms":bundle.payload["duration_ms"],
            "started_utc_ms":bundle.payload["started_utc_ms"],"scope":bundle.manifest["scope"],
            "recipient":bundle.manifest["consent"]["recipient"],"digest":bundle.digest,
            "tracks":[{"role":t["role"],"segments":len(t["segments"]),
                       "anchors":{k:len(v) for k,v in t["anchors"].items()}} for t in bundle.payload["tracks"]]}


def load_bundles(paths, invite, roster, allow_unpinned=False):
    require(1<=len(paths)<=MAX_BUNDLES,"Supply 1–32 contribution files per merge.")
    by_epoch={}
    total=0
    for path in sorted(set(map(str,paths))):
        bundle=read_bundle(path,invite,roster,allow_unpinned)
        if bundle.key in by_epoch:
            require(bundle.digest==by_epoch[bundle.key].digest,
                    f"Conflicting versions of epoch {bundle.key}; choose one explicitly.")
            continue
        total+=len(canonical(bundle.payload))
        require(total<=MAX_JSON*4,"Aggregate payload too large; merge smaller batches.")
        by_epoch[bundle.key]=bundle
    return [by_epoch[k] for k in sorted(by_epoch)]


def merge(invite, paths, out, *, roster=None, allow_unpinned=False,
          manual_edges=(), clock_fallback=False, reference=None, audio_output=False):
    require(roster is not None or allow_unpinned,
            "Use an out-of-band verified, pinned roster; --allow-unpinned is explicit and identities are self-declared.")
    out=Path(out)
    require(not out.exists(),"Use a new output directory (existing files are not replaced).")
    bundles=load_bundles(paths,invite,roster,allow_unpinned)
    alignment,lanes,edges,conflicts=solve(bundles,manual_edges,clock_fallback,reference)
    rows,stats=merge_rows(bundles,alignment)
    out.parent.mkdir(parents=True,exist_ok=True)
    stage=Path(tempfile.mkdtemp(prefix=".mt-merge-",dir=out.parent))
    try:
        audio=[]
        if audio_output:
            for lane in lanes:
                result=render_lane(bundles,alignment,lane["lane"],stage/"audio"/lane["lane"])
                if result:
                    result["directory"]=f"audio/{lane['lane']}"
                    audio.append(result)
        report=write_results(stage,invite,rows,alignment,lanes,edges,conflicts,roster,bundles,stats,audio)
        report["identity_policy"]="pinned-roster" if roster is not None else "self-declared-unpinned-keys"
        atomic_json(stage/"report.json",report)
        require(not out.exists(),"Output appeared while merging.")
        stage.rename(out)
        return report
    finally:
        if stage.exists():shutil.rmtree(stage)


def main(argv=None):
    os.umask(0o077)
    p=argparse.ArgumentParser(description=__doc__)
    sub=p.add_subparsers(dest="cmd",required=True)
    q=sub.add_parser("init",help="Create a private meeting invitation; share it only with participants.")
    q.add_argument("--title",required=True);q.add_argument("--out",required=True)
    q=sub.add_parser("join",help="Generate local per-meeting identity and shareable public member card.")
    q.add_argument("invite");q.add_argument("--name",required=True);q.add_argument("--identity",required=True)
    q.add_argument("--public-out",required=True)
    q=sub.add_parser("roster",help="Pin out-of-band verified public member cards.")
    q.add_argument("invite");q.add_argument("cards",nargs="+");q.add_argument("--out",required=True)
    q.add_argument("--confirm-verified",action="store_true")
    q=sub.add_parser("export",help="Explicitly export one local capture epoch.")
    q.add_argument("invite");q.add_argument("--identity",required=True);q.add_argument("--session",required=True)
    q.add_argument("--out");q.add_argument("--roster",required=True)
    q.add_argument("--recipient",required=True, help="Exact verified recipient fingerprint from roster")
    q.add_argument("--confirm-share",action="store_true",help="Confirm authorization for this recipient and selected scope.")
    q.add_argument("--preview",action="store_true",help="Print sharing scope and counts only; do not write a bundle.")
    q.add_argument("--reference-anchors",action="store_true",help="Opt in to sharing hashed system-reference text cues (sensitive).")
    q.add_argument("--audio-anchors",action="store_true",help="Opt in to keyed spectral fingerprints from local/system WAVs (sensitive).")
    q.add_argument("--share-system-text",action="store_true",help="Opt in to complete system transcript, including other voices.")
    q.add_argument("--share-mic-audio",action="store_true",help="Opt in to raw own-mic PCM16 WAV.")
    q.add_argument("--shared-room",action="store_true",help="This microphone is not exclusive to one participant.")
    q.add_argument("--start-utc",help="Explicit ISO 8601 time with timezone for legacy capture")
    q.add_argument("--clock-uncertainty-ms",type=int)
    q=sub.add_parser("inspect",help="Verify and inspect an encrypted contribution addressed to this identity.")
    q.add_argument("invite");q.add_argument("bundle");q.add_argument("--roster",required=True);q.add_argument("--identity",required=True)
    q=sub.add_parser("merge",help="Merge encrypted contributions locally; only the intended verified recipient can decrypt them.")
    q.add_argument("invite");q.add_argument("bundles",nargs="*");q.add_argument("--inbox")
    q.add_argument("--roster",required=True);q.add_argument("--identity",required=True)
    q.add_argument("--out-dir",required=True)
    q.add_argument("--manual-anchors",help="JSON list of paired epoch times in milliseconds")
    q.add_argument("--reference",help="Reference epoch ID from inspect")
    q.add_argument("--clock-fallback",action="store_true",help="Use approximate UTC starts where shared evidence is missing.")
    q.add_argument("--audio-output",action="store_true",help="Render aligned stems/mixes ONLY for explicitly shared raw mic audio.")
    from collab_room import add_parser, run as run_room
    add_parser(sub)
    args=p.parse_args(argv)
    try:
        if args.cmd=="room":
            return run_room(args)
        if args.cmd=="init":
            inv=create_invite(args.title)
            atomic_json(args.out,inv,replace=False)
            print(f"Invitation created: {args.out} (share privately only with meeting participants).")
        else:
            inv=invitation(args.invite)
            if args.cmd=="join":
                if Path(args.identity).exists() or Path(args.public_out).exists() or Path(args.identity).resolve()==Path(args.public_out).resolve():
                    raise ValueError("Choose distinct new identity and public card paths.")
                private,public=create_identity(inv,args.name)
                atomic_json(args.identity,private,replace=False)
                atomic_json(args.public_out,public,replace=False)
                print(f"Member fingerprint: {public['participant_id']}\nShare only {args.public_out}; never share {args.identity}.")
            elif args.cmd=="roster":
                require(args.confirm_verified,"Verify participant names/key fingerprints out of band, then confirm with --confirm-verified.")
                cards=[read_json(path,64*1024) for path in args.cards]
                atomic_json(args.out,make_roster(inv,cards),replace=False)
                print(f"Roster pinned: {args.out}")
            elif args.cmd=="export":
                roster=load_roster(args.roster,inv)
                card=recipient_card(inv,args.identity,roster,args.recipient)
                options={"reference_anchors":args.reference_anchors,"audio_anchors":args.audio_anchors,
                         "system_text":args.share_system_text,"mic_audio":args.share_mic_audio,
                         "shared_room":args.shared_room,"start_utc":args.start_utc,
                         "clock_uncertainty_ms":args.clock_uncertainty_ms}
                if args.preview:
                    # No audio fingerprint computation in preview: scope/count
                    # only, and nothing is written or transmitted.
                    from collab_sidecar import SIDECAR
                    local=read_json(Path(args.session)/SIDECAR)
                    print(json.dumps({"meeting":inv["title"],"recipient":card["name"],"recipient_fingerprint":card["participant_id"],
                        "capture_id":local["capture_id"],"scope":dict(options,mic_text=True),
                        "tracks":[{"role":t["role"],"local_segment_count":len(t["segments"])}
                                  for t in local["tracks"]]},ensure_ascii=False,indent=2))
                else:
                    require(args.out and args.recipient,"Provide --out and --recipient")
                    export_encrypted(inv,args.identity,args.session,args.out,roster=roster,recipient=args.recipient,
                                  confirm_share=args.confirm_share,**options)
                    print(f"Encrypted contribution saved locally: {args.out}. Transfer to the agreed recipient explicitly.")
            elif args.cmd=="inspect":
                roster=load_roster(args.roster,inv)
                with tempfile.TemporaryDirectory(prefix="mt-private-") as private:
                    bundle=decrypt_encrypted(args.bundle,Path(private)/"inner.zip",inv,args.identity,roster)
                    result=inspect(bundle)
                    result["identity_policy"]="pinned-roster + encrypted recipient"
                print(json.dumps(result,ensure_ascii=False,indent=2))
            else:
                roster=load_roster(args.roster,inv)
                paths=list(args.bundles)
                if args.inbox:
                    inbox=Path(args.inbox)
                    require(inbox.is_dir(),"Inbox is not a directory.")
                    paths.extend(str(x) for x in sorted(inbox.glob("*.mtc")) if x.is_file() and not x.is_symlink())
                candidates=read_json(args.manual_anchors,1_000_000) if args.manual_anchors else []
                require(isinstance(candidates,list) and len(candidates)<=500,"Invalid manual anchor list")
                report=merge_encrypted(inv,paths,args.out_dir,roster=roster,identity=args.identity,
                             manual_edges=candidates,clock_fallback=args.clock_fallback,
                             reference=args.reference,audio_output=args.audio_output)
                print(f"Saved {args.out_dir}/meeting.transcript.md and timeline.jsonl, report.json")
                print(f"Alignment lanes: {len(report['lanes'])}; missing participants: {len(report['missing_participants'])}")
        return 0
    except (OSError,ValueError,RuntimeError,KeyError,TypeError,zipfile.BadZipFile,EOFError) as exc:
        print(f"Collaboration failed: {exc}",file=sys.stderr)
        return 1


if __name__=="__main__":
    sys.exit(main())
