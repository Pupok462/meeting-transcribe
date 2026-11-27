"""Attribution by provenance, conservative echo linking and overlap-aware output."""
from __future__ import annotations
import bisect
import difflib
import hashlib
import json
from collections import defaultdict
from pathlib import Path

from collab_bundle import tokens
from collab_sidecar import atomic_json, atomic_bytes, canonical


def stable_id(epoch, segment):
    return hashlib.sha256(f"{epoch}:{segment}".encode()).hexdigest()[:24]


def source_row(bundle, track, row, transform):
    participant=bundle.member["participant_id"]
    role=track["role"]
    shared=bundle.manifest["scope"]["shared_room"]
    start=round(transform["rate"]*row["start_ms"]+transform["offset_ms"])
    end=round(transform["rate"]*row["end_ms"]+transform["offset_ms"])
    return {"id":stable_id(bundle.key,row["id"]), "lane":transform["lane"],
            "participant_id":participant if role=="mic" and not shared else None,
            "speaker":bundle.member["name"] if role=="mic" and not shared else
                      f"Shared mic ({bundle.member['name']}'s device)" if role=="mic" else "Unknown remote",
            "attribution":"participant-device" if role=="mic" and not shared else
                          "shared-microphone" if role=="mic" else "unattributed-system",
            "start_ms":max(0,start),"end_ms":max(0,end),
            "alignment_uncertainty_ms":transform["uncertainty_ms"],
            "text":row["text"],"role":role,
            "sources":[{"epoch":bundle.key,"segment":row["id"],"role":role,
                        "start_ms":row["start_ms"],"end_ms":row["end_ms"],"text":row["text"]}],
            "possible_echo":[],"overlaps":[],"alternatives":[]}


def similarity(x,y):
    a,b=tokens(x)[:400],tokens(y)[:400]
    # Short/common interjections and partial coincidences cannot establish a duplicate.
    if min(len(a),len(b))<5 or min(len(a),len(b))/max(len(a),len(b))<0.65:
        return 0.0
    return difflib.SequenceMatcher(None,a,b,autojunk=False).ratio()


def comparable(a,b):
    if a["lane"]!=b["lane"] or a["alignment_uncertainty_ms"]+b["alignment_uncertainty_ms"]>4000:
        return False
    tolerance=min(3000,750+a["alignment_uncertainty_ms"]+b["alignment_uncertainty_ms"])
    return abs(a["start_ms"]-b["start_ms"])<=tolerance and max(a["start_ms"],b["start_ms"])<=min(a["end_ms"],b["end_ms"])+400


class TimeIndex:
    def __init__(self, rows):
        self.parts=defaultdict(list);self.starts={}
        for row in rows:self.parts[row["lane"]].append(row)
        for lane,values in self.parts.items():
            values.sort(key=lambda r:(r["start_ms"],r["id"]))
            self.starts[lane]=[r["start_ms"] for r in values]
    def nearby(self,row):
        lane=row["lane"];starts=self.starts.get(lane,[])
        left=bisect.bisect_left(starts,row["start_ms"]-3000)
        right=bisect.bisect_right(starts,row["start_ms"]+3000)
        return self.parts.get(lane,[])[left:right]


def merge_rows(bundles,alignment):
    mics=[];systems=[]
    for b in sorted(bundles,key=lambda x:x.key):
        for t in b.payload["tracks"]:
            for row in t["segments"]:
                item=source_row(b,t,row,alignment[b.key])
                (mics if t["role"]=="mic" else systems).append(item)
    idx=TimeIndex(mics)
    linked=0;ambiguous=0
    unidentified=[]
    # Remote copies can corroborate a uniquely matching device observation.
    for s in systems:
        owner=s["sources"][0]["epoch"].split(":")[0]
        matches=[]
        for m in idx.nearby(s):
            if m["sources"][0]["epoch"].split(":")[0]==owner or not comparable(s,m):continue
            sim=similarity(s["text"],m["text"])
            if sim>=0.8:matches.append((sim,m))
        matches.sort(key=lambda x:(-x[0],x[1]["id"]))
        if len(matches)==1 or (len(matches)>1 and matches[0][0]-matches[1][0]>=0.15):
            m=matches[0][1]
            m["sources"].extend(s["sources"]);linked+=1
        else:
            if matches:
                s["alternatives"]=[m["id"] for _,m in matches];ambiguous+=1
            unidentified.append(s)
    # Preserve independent microphones, even near-identical utterances.
    # Flag plausible leakage, never silently delete a participant's own source.
    possible=0
    for m in mics:
        for other in idx.nearby(m):
            if m["id"]>=other["id"] or m["sources"][0]["epoch"]==other["sources"][0]["epoch"]:continue
            if comparable(m,other) and similarity(m["text"],other["text"])>=0.85:
                m["possible_echo"].append(other["id"])
                other["possible_echo"].append(m["id"]);possible+=1
    # Unmatched system copies from different devices may describe the same
    # unknown speaker. Link unique strong matches, not anonymous names.
    unknown_idx=TimeIndex(unidentified)
    removed=set()
    for s in sorted(unidentified,key=lambda r:(r["lane"],r["start_ms"],r["id"])):
        if s["id"] in removed:continue
        for other in unknown_idx.nearby(s):
            if other["id"]==s["id"] or other["id"] in removed:continue
            if s["sources"][0]["epoch"]==other["sources"][0]["epoch"]:continue
            if s["alternatives"] or other["alternatives"]:continue
            if not comparable(s,other) or similarity(s["text"],other["text"])<0.88:continue
            if s["id"]>other["id"]:continue
            s["sources"].extend(other["sources"]);removed.add(other["id"]);linked+=1
    rows=mics+[s for s in unidentified if s["id"] not in removed]
    rows.sort(key=lambda r:(r["lane"],r["start_ms"],r["end_ms"],r["id"]))
    # Sweep actual intervals, preserving overlaps rather than serializing turns.
    active=defaultdict(list)
    for row in rows:
        if row["role"]!="mic":continue
        lane=row["lane"]
        active[lane]=[x for x in active[lane] if x["end_ms"]>row["start_ms"]]
        for other in active[lane]:
            if other["sources"][0]["epoch"].split(":")[0]==row["sources"][0]["epoch"].split(":")[0]:continue
            if min(other["end_ms"],row["end_ms"])-max(other["start_ms"],row["start_ms"])>=150:
                row["overlaps"].append(other["id"]);other["overlaps"].append(row["id"])
        active[lane].append(row)
    for row in rows:
        row["possible_echo"].sort();row["overlaps"].sort();row["alternatives"].sort()
        row["sources"].sort(key=lambda x:(x["epoch"],x["segment"]))
    return rows,{"mic_segments":len(mics),"system_segments":len(systems),"linked_system_copies":linked,
                 "ambiguous_system_segments":ambiguous,"possible_mic_echo_pairs":possible,
                 "unattributed_system_rows":sum(r["role"]=="system" for r in rows)}


def markdown_escape(text):
    # Keep literal utterances and names from becoming Markdown headings/links.
    return str(text).replace("\\","\\\\").replace("\n"," ").replace("\r"," ").replace("<","\\<").replace(">","\\>").replace("[","\\[").replace("]","\\]").replace("*","\\*").replace("`","\\`")


def stamp(value):
    h,rem=divmod(max(0,value),3600000);m,rem=divmod(rem,60000);s,ms=divmod(rem,1000)
    return f"{h:02d}:{m:02d}:{s:02d}.{ms:03d}"


def write_results(out, invite, rows, alignment, lanes, edges, conflicts, roster, bundles, stats, audio=None):
    out=Path(out)
    participants={b.member["participant_id"] for b in bundles}
    missing=[{"participant_id":pid,"name":card["name"]} for pid,card in sorted((roster or {}).items()) if pid not in participants]
    report={"schema":1,"meeting_id":invite["meeting_id"],"title":invite["title"],
            "lanes":lanes,"alignment":alignment,"edges":edges,"closure_conflicts":conflicts,
            "missing_participants":missing,
            "contributions":[{"epoch":b.key,"digest":b.digest,"participant":b.member["name"],
                              "scope":b.manifest["scope"],"stitched_legacy":b.payload["stitched_legacy"]} for b in sorted(bundles,key=lambda x:x.key)],
            "statistics":stats,"audio":audio or [],
            "empty_mic_epochs":[b.key for b in bundles if not next(t for t in b.payload["tracks"] if t["role"]=="mic")["segments"]],
            "untimed_segments":sum(t.get("untimed",0) for b in bundles for t in b.payload["tracks"]),
            "limitations":["Speaker identity is a pinned participant device, not biometric verification.",
                           "Shared microphones and loudspeaker leakage may produce ambiguous attribution.",
                           "Timing uncertainty includes approximate network delay; disconnected lanes are not synchronized.",
                           "Unknown remote speech cannot be assigned to an absent participant without evidence."]}
    atomic_json(out/"report.json",report)
    atomic_bytes(out/"timeline.jsonl",b"".join(canonical(row)+b"\n" for row in rows))
    md=["# "+markdown_escape(invite["title"]), "",
        f"Contributions: {len(bundles)} | participants: {len(participants)} | timeline lanes: {len(lanes)}",
        "Speaker names indicate participant-device provenance, not verified human identity.",
        "Overlapping intervals are retained; possible echoes are flagged, not silently erased.", ""]
    if roster is None:md+=["**Warning:** participant keys were not pinned; displayed names are self-declared.",""]
    if missing:md+=["Missing contributions: "+", ".join(markdown_escape(x["name"]) for x in missing),""]
    if len(lanes)>1:md+=["**Warning:** separate timeline lanes could not be synchronized. Do not compare their timestamps directly.",""]
    if conflicts:md+=["**Warning:** inconsistent alignment edges; review report.json.",""]
    for lane in lanes:
        md += ["## "+lane["lane"],""]
        for row in rows:
            if row["lane"]!=lane["lane"]:continue
            marks=[]
            if row["overlaps"]:marks.append("overlap")
            if row["possible_echo"]:marks.append("possible echo")
            if row["alternatives"]:marks.append("ambiguous source")
            if row["alignment_uncertainty_ms"]>1500:marks.append("approximate timing")
            suffix=(" — "+", ".join(marks)) if marks else ""
            md += [f"**{markdown_escape(row['speaker'])}** [{stamp(row['start_ms'])}–{stamp(row['end_ms'])}]{suffix}",
                   markdown_escape(row["text"]),""]
    atomic_bytes(out/"meeting.transcript.md","\n".join(md).encode("utf-8")+b"\n")
    return report
