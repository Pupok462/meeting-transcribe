"""Reproducible synthetic benchmark: independent clocks and lossy remote evidence."""
from __future__ import annotations
import json
import random
import statistics
import tempfile
from pathlib import Path

from collab_secure import merge_encrypted, export_encrypted
from collab_bundle import create_invite, create_identity
from collab_sidecar import atomic_json, from_rows, write_session

WORDS=("migration schema deployment observability quality service deadline database "
       "vector pipeline semantic model token graph reliability cache latency "
       "forecast integration prototype dashboard incident recovery monitor "
       "contract queue testing validation inference container metrics review "
       "router topology").split()


def simulate(n,seed=20261127):
    rng=random.Random(seed+n)
    with tempfile.TemporaryDirectory() as d:
        root=Path(d)
        invite=create_invite(f"synthetic-{n}")
        events=[]
        for i in range(n*6):
            who=i%n
            # Explicit overlap every seventh utterance.
            start=10000+i*8500-(6000 if i%7==0 and i else 0)
            text=" ".join(rng.sample(WORDS,11))+f" decision {i}"
            events.append((who,start,start+4500,text))
        roster={};paths=[];clock=[];member_ids=[];captures=[]
        for person in range(n):
            rate=1.0 if person==0 else 1+rng.uniform(-.0018,.0018)
            offset=0 if person==0 else rng.randint(-3200,3200)
            clock.append((rate,offset))
            priv,member=create_identity(invite,f"Peer-{person}")
            member_ids.append(member["participant_id"])
            identity=root/f"peer-{person}.private.json";atomic_json(identity,priv)
            roster[member["participant_id"]]=member
            session=root/f"capture-{person}";session.mkdir()
            local=lambda ms:round((ms-offset)/rate)
            own=[];remote=[]
            for who,a,b,text in events:
                if who==person:
                    own.append((local(a)/1000,local(b)/1000,None,text))
                elif rng.random()>.14:
                    latency=rng.randint(80,550)
                    if rng.random()<.25:
                        words=text.split();words[rng.randrange(1,len(words)-1)]="approximation";heard=" ".join(words)
                    else:heard=text
                    remote.append((local(a+latency)/1000,local(b+latency)/1000,None,heard))
            tracks=[from_rows("mic",session/"me.wav",own,0,own[-1][1]),
                    from_rows("system",session/"them.wav",remote,0,max((x[1] for x in remote),default=1))]
            write_session(session,tracks,"synthetic","en",{"capture_id":f"{person+1:032x}"})
            bundle=root/f"p-{person}.mtc"
            captures.append((identity,session,bundle))
            paths.append(bundle)
        for identity,session,bundle in captures:
            export_encrypted(invite,identity,session,bundle,roster=roster,recipient=member_ids[0],
                             confirm_share=True,reference_anchors=True,system_text=True)
        ref=member_ids[0]+":"+f"{1:032x}"
        out=root/"result"
        report=merge_encrypted(invite,paths,out,roster=roster,identity=captures[0][0],reference=ref)
        rows=[json.loads(l) for l in (out/"timeline.jsonl").read_text().splitlines()]
        own={r["text"]:r for r in rows if r["role"]=="mic"}
        first=events[0]
        actual_origin=own[first[3]]["start_ms"]-first[1]
        errors=[abs(own[text]["start_ms"]-actual_origin-a) for who,a,b,text in events]
        correct=sum(own[text]["participant_id"]==member_ids[who] for who,a,b,text in events)
        expected_overlap=set()
        for i,(a,at,ae,_t) in enumerate(events):
            for j,(b,bt,be,_u) in enumerate(events[i+1:],i+1):
                if a!=b and min(ae,be)-max(at,bt)>=150:expected_overlap.add((i,j))
        recovered=sum(own[events[j][3]]["id"] in own[events[i][3]]["overlaps"] for i,j in expected_overlap)
        return {"devices":n,"mic_utterances":len(events),"attribution_correct":correct,
                "timeline_lanes":len(report["lanes"]),"mean_relative_error_ms":round(statistics.mean(errors),1),
                "p95_relative_error_ms":sorted(errors)[int(.95*(len(errors)-1))],
                "overlap_pairs":len(expected_overlap),"overlap_pairs_recovered":recovered,
                "linked_system_copies":report["statistics"]["linked_system_copies"],
                "unattributed_system_rows":report["statistics"]["unattributed_system_rows"]}


def main():
    results=[simulate(n) for n in (2,4,8)]
    print(json.dumps(results,indent=2))
    for row in results:
        assert row["timeline_lanes"]==1, row
        assert row["attribution_correct"]==row["mic_utterances"], row
        assert row["mean_relative_error_ms"]<1000, row
        assert row["overlap_pairs_recovered"]==row["overlap_pairs"], row


if __name__=="__main__":main()
