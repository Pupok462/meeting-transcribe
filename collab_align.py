"""Robust graph alignment of independent recording epochs.

Pairwise fit left_ms = rate * right_ms + offset. Acoustic and lexical
landmarks are approximate observations, not perfect clock or network probes.
"""
from __future__ import annotations
import heapq
import itertools
import math
import statistics
from dataclasses import dataclass, asdict

MAX_RATE_ERROR = 0.035
MAX_MATCHES = 3000


@dataclass(frozen=True)
class Fit:
    rate: float
    offset_ms: float
    support: int
    span_ms: float
    residual_ms: float
    uncertainty_ms: float
    method: str

    def inverse(self):
        return Fit(1/self.rate, -self.offset_ms/self.rate, self.support,
                   self.span_ms*self.rate, self.residual_ms/self.rate,
                   self.uncertainty_ms/self.rate, self.method)


def median(values):
    return float(statistics.median(values))


def sample(rows, limit):
    if len(rows) <= limit:
        return rows
    return [rows[round(i * (len(rows) - 1) / (limit - 1))] for i in range(limit)]


def unique_times(items):
    result = {}
    duplicate = set()
    for token, at in items:
        if token in result and abs(at - result[token]) > 200:
            duplicate.add(token)
        else:
            result[token] = at
    for k in duplicate:
        result.pop(k, None)
    return result


def matched(left, right):
    a = left if isinstance(left, dict) else unique_times(left)
    b = right if isinstance(right, dict) else unique_times(right)
    points = sorted(set((b[k], a[k]) for k in a.keys() & b.keys()))
    return sample(points, MAX_MATCHES)


def consensus(points, rate, tol):
    offsets = sorted((y - rate*x, x, y) for x, y in points)
    start = 0
    best = (0, 0)
    for end, item in enumerate(offsets):
        while item[0] - offsets[start][0] > tol * 2:
            start += 1
        if end + 1 - start > best[1] - best[0]:
            best = start, end + 1
    cluster = offsets[best[0]:best[1]]
    if not cluster:
        return [], 0, math.inf
    intercept = median([r[0] for r in cluster])
    selected = [(x, y) for x, y in points if abs(y - rate*x - intercept) <= tol]
    residual = median([abs(y - rate*x - intercept) for x, y in selected]) if selected else math.inf
    return selected, intercept, residual


def fit_points(points, kind="text", manual=False):
    """Robust bounded affine regression with temporal support requirements."""
    points = sorted(set((float(x), float(y)) for x, y in points))
    if not points:
        return None
    tol = 200 if kind == "audio" else 1100
    if manual:
        tol = 500
    need = 1 if manual else (6 if kind == "audio" else 4)
    min_span = 0 if manual else (3000 if kind == "audio" else 5000)
    if len(points) < need:
        return None
    rates = {1.0}
    # Candidate slopes drawn from a bounded deterministic sample of distant time
    # pairs. A single phrase or short observation never establishes clock drift.
    grid = sample(points, 22)
    for (x1, y1), (x2, y2) in itertools.combinations(grid, 2):
        if abs(x2 - x1) < 20_000:
            continue
        rate = (y2 - y1) / (x2 - x1)
        if abs(rate - 1) <= MAX_RATE_ERROR:
            rates.add(round(rate, 7))
    best = None
    for rate in sorted(rates):
        selected, offset, res = consensus(points, rate, tol)
        if len(selected) < need or (not manual and len(points)>=12 and len(selected)<len(points)*0.15):
            continue
        span = max(x for x, _ in selected) - min(x for x, _ in selected)
        if span < min_span:
            continue
        if not manual and len({int(x//2000) for x, _ in selected}) < 2:
            continue
        if rate != 1 and span < 20_000:
            continue
        # Spread matters: repeated landmarks from one utterance are not enough.
        score = (len({int(x//2000) for x, _ in selected}), len(selected),
                 -res, -abs(rate-1))
        if best is None or score > best[0]:
            best = (score, rate, offset, selected, res, span)
    if best is None:
        return None
    _, rate, offset, selected, res, span = best
    # Refine on inliers, but only estimate a slope from well-separated anchors.
    if span >= 20_000:
        grid = sample(selected, 30)
        slopes = [(b[1]-a[1])/(b[0]-a[0]) for a,b in itertools.combinations(grid,2)
                  if abs(b[0]-a[0]) >= 20_000 and
                  abs((b[1]-a[1])/(b[0]-a[0])-1) <= MAX_RATE_ERROR]
        if slopes:
            refined = median(slopes)
            new, new_offset, new_res = consensus(points, refined, tol)
            if len(new) >= len(selected)*0.95 and new_res <= res + tol*0.1:
                selected, rate, offset, res = new, refined, new_offset, new_res
                span = max(x for x,_ in selected)-min(x for x,_ in selected)
    if span < 20_000:
        rate = 1.0
        offset = median([y-x for x,y in selected])
        res = median([abs(y-x-offset) for x,y in selected])
    # Text anchor interpolation is approximate; one manual anchor is offset-only.
    uncertainty = max(80 if manual else (130 if kind == "audio" else 750), res * 2)
    if span < 20_000:
        uncertainty += 250
    return Fit(rate, offset, len(selected), span, res, uncertainty,
               "manual" if manual else kind)


def track(bundle, role, kind):
    if not hasattr(bundle, "_anchor_index"):
        bundle._anchor_index = {}
    key = (role, kind)
    if key not in bundle._anchor_index:
        t = next((t for t in bundle.payload["tracks"] if t["role"] == role), None)
        bundle._anchor_index[key] = unique_times(t.get("anchors", {}).get(kind, [])) if t else {}
    return bundle._anchor_index[key]


def pair_fit(left, right):
    if left.member["participant_id"] == right.member["participant_id"]:
        # Different captures can be linked by shared references, but mic-to-mic
        # copying could be the same capture being reused; don't infer that here.
        roles = [("system", "system")]
    else:
        roles = [("mic", "system"), ("system", "mic"), ("system", "system")]
    candidates = []
    for kind in ("audio", "text"):
        results = {}
        for a, b in roles:
            fit = fit_points(matched(track(left,a,kind), track(right,b,kind)), kind)
            if fit:
                results[(a,b)] = fit
        forward = results.get(("mic","system"))
        reverse = results.get(("system","mic"))
        contradictory = False
        if forward and reverse:
            # Speech delivery delay has opposite signs in the two directions.
            # Average the intercepts; asymmetry remains uncertainty, not a guarantee.
            cap_mid = right.payload["duration_ms"]/2
            discrepancy = abs((forward.rate-reverse.rate)*cap_mid + forward.offset_ms-reverse.offset_ms)
            rate = (forward.rate+reverse.rate)/2
            if abs(forward.rate-reverse.rate) <= 0.01 and discrepancy <= 6000:
                candidates.append(Fit(rate, (forward.offset_ms+reverse.offset_ms)/2,
                    forward.support+reverse.support, max(forward.span_ms,reverse.span_ms),
                    max(forward.residual_ms,reverse.residual_ms),
                    max(forward.uncertainty_ms,reverse.uncertainty_ms)+discrepancy/2,
                    f"bidirectional-{kind}"))
            else:
                contradictory = True
        for (a,b), fit in results.items():
            if contradictory and a != b:
                continue
            penalty = (350 if kind=="audio" else 900) if a==b else (750 if kind=="audio" else 1700)
            candidates.append(Fit(fit.rate, fit.offset_ms, fit.support, fit.span_ms,
                                  fit.residual_ms, fit.uncertainty_ms+penalty,
                                  f"{a}-{b}-{kind}"))
    if not candidates:
        return None
    return min(candidates, key=lambda f:(f.uncertainty_ms, -f.span_ms, -f.support, f.method))


def utc_fit(left,right):
    a,b = left.payload["started_utc_ms"],right.payload["started_utc_ms"]
    if a is None or b is None or abs(a-b)>5*3600*1000:
        return None
    uncertainties = [left.payload["clock_uncertainty_ms"],right.payload["clock_uncertainty_ms"]]
    u=sum(v if v is not None else 10_000 for v in uncertainties)+1000
    return Fit(1.0,b-a,0,0,0,max(u,1000),"utc-approximate")


def solve(bundles, manual_edges=(), clock_fallback=False, reference=None):
    """Find best connected alignment lanes, never force disconnected clocks."""
    by_key = {b.key:b for b in bundles}
    keys=sorted(by_key)
    if reference is not None and reference not in by_key:
        raise ValueError("Unknown reference epoch; use inspect to obtain epoch IDs.")
    grouped={}
    for row in manual_edges:
        left,right=row["left_epoch"],row["right_epoch"]
        if left==right or left not in by_key or right not in by_key:
            raise ValueError("Manual anchor references unknown or same epoch.")
        a,b = row["left_ms"],row["right_ms"]
        if type(a) is not int or type(b) is not int or not (0<=a<=by_key[left].payload["duration_ms"] and 0<=b<=by_key[right].payload["duration_ms"]):
            raise ValueError("Manual anchor time outside epoch")
        pair=tuple(sorted((left,right)))
        grouped.setdefault(pair,[]).append((b,a) if pair[0]==left else (a,b))
    graph={k:[] for k in keys}
    report=[]
    for left,right in itertools.combinations(keys,2):
        fit=fit_points(grouped[(left,right)],manual=True) if (left,right) in grouped else pair_fit(by_key[left],by_key[right])
        if (left,right) in grouped and (fit is None or fit.support != len(set(grouped[(left,right)]))):
            raise ValueError("Manual anchors are mutually inconsistent.")
        if fit is None and clock_fallback:
            fit=utc_fit(by_key[left],by_key[right])
        if fit is None:
            continue
        # Reject non-overlapping fitted epochs unless manual/clock anchors
        # explicitly establish a relation (late join and early leave allowed).
        if not (fit.method.startswith(("manual","utc"))):
            start,end=fit.offset_ms,fit.offset_ms+fit.rate*by_key[right].payload["duration_ms"]
            if end < -3000 or start > by_key[left].payload["duration_ms"]+3000:
                continue
        graph[left].append((right,fit))
        graph[right].append((left,fit.inverse()))
        report.append({"left":left,"right":right,**asdict(fit)})
    remaining=set(keys)
    results={}
    lanes=[]
    while remaining:
        root=reference if reference in remaining else min(remaining,key=lambda k:(-len(graph[k]),k))
        best={root:(0.0,1.0,0.0,0.0,())}
        heap=[(0.0,root)]
        while heap:
            cost,key=heapq.heappop(heap)
            if cost!=best[key][0]: continue
            _,a,b,u,methods=best[key]
            for other,fit in graph[key]:
                if other not in remaining: continue
                nu=u+abs(a)*fit.uncertainty_ms
                nc=nu+100*(len(methods)+1)
                if other not in best or nc<best[other][0]:
                    best[other]=(nc,a*fit.rate,a*fit.offset_ms+b,nu,methods+(fit.method,))
                    heapq.heappush(heap,(nc,other))
        # Timeline starts at earliest capture start within this connected component.
        origin=min(v[2] for v in best.values())
        lane=f"lane-{len(lanes)+1}"
        lanes.append({"lane":lane,"reference":root,"epochs":sorted(best),
                      "connected":len(best)>1})
        for key,(_,a,b,u,methods) in best.items():
            results[key]={"lane":lane,"rate":a,"offset_ms":b-origin,
                          "uncertainty_ms":round(u,2),"methods":list(methods),
                          "status":"unaligned" if len(best)==1 and len(keys)>1 else
                                   "approximate" if "utc-approximate" in methods else "aligned"}
        remaining.difference_update(best)
    conflicts=[]
    for edge in report:
        left,right=results[edge["left"]],results[edge["right"]]
        if left["lane"]!=right["lane"]: continue
        t=by_key[edge["right"]].payload["duration_ms"]/2
        pred_l=left["rate"]*(edge["rate"]*t+edge["offset_ms"])+left["offset_ms"]
        pred_r=right["rate"]*t+right["offset_ms"]
        error=abs(pred_l-pred_r)
        if error> max(1000,left["uncertainty_ms"]+right["uncertainty_ms"]+edge["uncertainty_ms"]):
            conflicts.append({"left":edge["left"],"right":edge["right"],"closure_error_ms":round(error)})
    conflicted_lanes = {results[x["left"]]["lane"] for x in conflicts}
    for obj in results.values():
        if obj["lane"] in conflicted_lanes:
            obj["status"] = "conflicted"
            obj["uncertainty_ms"] = max(obj["uncertainty_ms"], 5000)
    return results,lanes,report,conflicts
