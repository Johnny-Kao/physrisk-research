"""E3-only experiment. Native curve sampling; no finance/aggregation changes."""
from __future__ import annotations

import argparse
import atexit
import hashlib
import json
import os
from pathlib import Path
import resource
import statistics
import time
import xml.etree.ElementTree as ET

import numpy as np
from physrisk.kernel.curve import ExceedanceCurve, to_exceedance_curve

AUDIT = os.environ.get("E3_AUDIT") == "1"
COUNTS = {"direct": 0, "inplace": 0, "native": 0, "draws": 0, "zeros": 0}
if AUDIT:
    atexit.register(lambda: print("E3_ROUTE " + json.dumps(COUNTS), flush=True))


def exact(a, b):
    assert a.shape == b.shape and a.dtype == b.dtype
    assert a.tobytes() == b.tobytes(), "raw float bytes differ"


def candidate(curve, uniforms):
    """Internal finite native float32 RNG row only; public get_samples unchanged.

    No persistent prepared-state cache: curve values/probabilities can be mutable.
    Same np.interp call and threshold as native, with in-place zeroing where
    left-clamped zero cannot be proved. Neither path changes RNG or caller order.
    """
    if (type(curve) is not ExceedanceCurve or type(uniforms) is not np.ndarray
            or uniforms.dtype != np.float32 or uniforms.ndim != 1):
        return curve.get_samples(uniforms), "native"
    # Native generation guarantees finite uniforms in [0, 1].
    p, y = curve.probs, curve.values
    if (p.ndim != 1 or y.ndim != 1 or p.size == 0 or p.size != y.size
            or p.dtype not in (np.dtype("float32"), np.dtype("float64"))
            or y.dtype not in (np.dtype("float32"), np.dtype("float64"))):
        return curve.get_samples(uniforms), "native"
    x = 1.0 - p
    threshold = 1.0 - p[0]
    # Match native interpolation even for valid duplicate knots. Prove left
    # clamp and equality at the threshold both produce positive zero.
    direct = False
    if y[0] == 0.0 and not np.signbit(y[0]) and x[0] == threshold:
        if np.isfinite(x).all() and np.all(x[1:] >= x[:-1]):
            end = np.searchsorted(x, x[0], side="right")
            head = y[:end]
            direct = bool(np.all(head == 0.0) and not np.any(np.signbit(head)))
    out = np.interp(uniforms, x, y)
    if direct:
        return out, "direct"
    # np.where evaluates a bool mask and allocates a second float64 result.
    # Use the same > test, including NaN comparison semantics, then overwrite
    # only the excluded positions in the newly owned output.
    keep = uniforms > threshold
    np.logical_not(keep, out=keep)
    np.putmask(out, keep, 0.0)
    return out, "inplace"


def sample_native_row(curve, uniforms):
    out, route = candidate(curve, uniforms)
    if AUDIT:
        exact(curve.get_samples(uniforms), out)
        COUNTS[route] += 1
        COUNTS["draws"] += out.size
        COUNTS["zeros"] += int(np.count_nonzero(out == 0))
    return out


def make_curves(case):
    # Native exceedance construction from explicit synthetic loss distributions.
    # Dense/sparse controls, and a nonzero first ordinate forcing in-place.
    p = 0.9 if case == "dense" else 0.05
    return [
        to_exceedance_curve(np.array([0., .1, .3, .6, 1.]), np.array([p*.4,p*.3,p*.2,p*.1])),
        to_exceedance_curve(np.array([.1, .2, .4, .7, 1.]), np.array([p*.4,p*.3,p*.2,p*.1])),
    ]


def contract():
    rng = np.random.default_rng(111)
    routes = set()
    n = 0
    for dtype in (np.float32, np.float64):
        for probs, values in [
            ([.05,.03,.01,0.],[0.,.1,.5,1.]),
            ([.05,.05,.01,0.],[0.,0.,.5,1.]),
            ([.05,.05,.01,0.],[0.,.2,.5,1.]),
            ([.05,.03,.01,0.],[-0.,.1,.5,1.]),
            ([.9,.5,.2,0.],[.1,.2,.5,1.]),
            ([0.],[0.]), ([.5],[.1]), ([.5,.5],[0.,0.]),
            ([.5,.5],[0.,.3]), ([1.,0.],[0.,1.]),
        ]:
            c = ExceedanceCurve(np.array(probs,dtype=dtype),np.array(values,dtype=dtype))
            knots = (1.0-c.probs).astype(np.float32)
            near = np.concatenate([knots,np.nextafter(knots,np.float32(-np.inf)),
                np.nextafter(knots,np.float32(np.inf))])
            u = np.concatenate([np.array([0.,1.],dtype=np.float32),
                near[(near>=0)&(near<=1)],1.0-rng.random(4097,dtype=np.float32)])
            for row in (u, u[::2], u[:0], u[:1]):
                a, route = candidate(c,row)
                exact(c.get_samples(row),a); routes.add(route); n+=1
            # Explicit mutation must not leave stale prepared state.
            c.values[0] = .01
            a, route = candidate(c,u); exact(c.get_samples(u),a); n+=1
    for c in make_curves("sparse")+make_curves("dense"):
        for dtype in (np.float32,np.float64):
            u=1.0-rng.random(1001,dtype=dtype)
            a, route=candidate(c,u); exact(c.get_samples(u),a); routes.add(route); n+=1
    assert {"direct","inplace","native"} <= routes, routes
    # Native public method untouched (NaN, float64, different array shapes).
    c=ExceedanceCurve([.5,0.],[0.,1.])
    assert c.get_samples(np.array([np.nan]))[0] == 0.
    print("E3_CONTRACT",json.dumps({"cases":n,"routes":sorted(routes),"numpy":np.__version__}),flush=True)


def bench(mode, case):
    rng = np.random.default_rng(111)
    csv = make_curves("dense" if case == "dense" else "sparse")
    rows, events, batches = (4, 2000000, 2) if case=="wide" else (4096,1001,3)
    digest=hashlib.sha256()
    counts={"direct":0,"inplace":0,"native":0}
    sample_cpu=0.
    start_cpu=time.process_time(); start_wall=time.perf_counter()
    for _ in range(batches):
        inv=rng.random((rows,events),dtype=np.float32)
        for i in range(rows):
            u=1.0-inv[i]
            c=csv[i%len(csv)]
            start=time.process_time()
            if mode=="native":
                out=c.get_samples(u); route="native"
            else:
                out,route=candidate(c,u)
            sample_cpu+=time.process_time()-start
            counts[route]+=1
            digest.update(out.tobytes())
            del out
        del inv
    result=dict(mode=mode,case=case,rows=rows,events=events,batches=batches,
        draws=rows*events*batches,digest=digest.hexdigest(),
        rng_state=rng.bit_generator.state,counts=counts,
        sample_cpu=sample_cpu,worker_cpu=time.process_time()-start_cpu,
        worker_wall=time.perf_counter()-start_wall,
        peak_rss_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,
        numpy=np.__version__)
    print("E3_BENCH "+json.dumps(result,sort_keys=True),flush=True)


def patch(root):
    p=Path(root)/"src/physrisk/kernel/impact_aggregator.py"
    text=p.read_text()
    anchor="from physrisk.kernel.curve import ExceedanceCurve"
    assert text.count(anchor)==1
    text=text.replace(anchor,anchor+"\nfrom research_e3_sampling import sample_native_row")
    for kind in ("damage","disruption"):
        old=f"{kind}_curve.get_samples(quantiles)"
        assert text.count(old)==1, old
        text=text.replace(old,f"sample_native_row({kind}_curve, quantiles)")
    p.write_text(text)


def compare(root):
    root=Path(root)
    for case in ("sparse","dense","wide"):
        data=[]
        for f in sorted(root.glob(case+"-*.log")):
            data.extend(json.loads(l.split("E3_BENCH ",1)[1]) for l in f.read_text().splitlines() if l.startswith("E3_BENCH "))
        assert len(data)==6,(case,len(data))
        assert len({r["digest"] for r in data})==1,case
        assert len({json.dumps(r["rng_state"],sort_keys=True) for r in data})==1,case
        for mode in ("native","candidate"):
            subset=[r for r in data if r["mode"]==mode]
            assert len(subset)==3
            if mode=="candidate":
                assert all(r["counts"]["direct"]>0 and r["counts"]["inplace"]>0 for r in subset)
            print("E3_SUMMARY",json.dumps({"case":case,"mode":mode,**{
                k:statistics.median(r[k] for r in subset) for k in
                ("sample_cpu","worker_cpu","worker_wall","peak_rss_kib")},
                "trials":subset}),flush=True)


def junit(a,b):
    def outcomes(path):
        return sorted((x.attrib.get("classname"),x.attrib.get("name"),
            tuple(t.tag for t in x if t.tag in ("skipped","failure","error")))
            for x in ET.parse(path).iter("testcase"))
    x,y=outcomes(a),outcomes(b)
    assert x and x==y
    print("E3_JUNIT_PARITY",len(x),flush=True)


if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("action",choices=["contract","bench","patch","compare","junit"])
    p.add_argument("args",nargs="*")
    a=p.parse_args()
    if a.action=="contract": contract()
    elif a.action=="bench": bench(*a.args)
    elif a.action=="patch": patch(*a.args)
    elif a.action=="compare": compare(*a.args)
    else: junit(*a.args)
