"""L1 decision/sign-off checks against the exact upstream simulation function."""
import ast
import json
import os
import resource
import sys
import time
from unittest.mock import patch
import numpy as np
from physrisk.kernel import impact_aggregator as ia
import research_leverage as workloads

CANDIDATE = ia._run_simulation
BASE_SHA = "d0d2422c7e7d9ecd0d9fbc1c224a01797bf9cb04"
def load_baseline():
    with open(os.environ["L1_BASELINE_SOURCE"]) as f:
        tree = ast.parse(f.read())
    fn = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "_run_simulation")
    ns = dict(vars(ia))
    exec(compile(ast.Module(body=[fn], type_ignores=[]), "<upstream-baseline>", "exec"), ns)
    return ns["_run_simulation"]
BASE = load_baseline()

workloads.CASES.update({
    "large100k": (100000, .01, 0., 50000, 1000, False),
    "single_batch": (100, .1, .25, 128, 128, True),
    "partial_batch": (100, .1, .25, 513, 128, True),
    "zero_events": (100, .1, 0., 0, 128, False),
    "chronic_insured": (100, 0., 1., 512, 128, True),
    "sparse_insured": (3000, .01, 0., 4096, 256, True),
})
def invoke(fn, run, raw=False):
    captured = {}
    def wrapper(*args, **kwargs):
        value = fn(*args, **kwargs)
        if raw:
            captured.update(value)
        return value
    with patch.object(ia,"_run_simulation",wrapper):
        try:
            return run(), captured, None
        except Exception as exc:
            return None, captured, (type(exc).__name__, str(exc))

def compare(name):
    run = workloads.workload(name)
    a, ar, ae = invoke(BASE,run,True)
    b, br, be = invoke(CANDIDATE,run,True)
    assert ae == be, (ae,be)
    assert list(ar) == list(br), "raw key order differs"
    for k in ar:
        np.testing.assert_array_equal(ar[k],br[k])
    if ae is None:
        workloads.equal(a,b)
    return {"case":name,"status":"PASS" if ae is None else "BASELINE_ERROR_MATCH",
            "baseline_error":ae,"raw_keys":len(ar)}

def measure(name, fn):
    run=workloads.workload(name)
    with patch.object(ia,"_run_simulation",fn):
        start=time.perf_counter()
        result=run()
        return {"seconds":time.perf_counter()-start,"peak_rss_kib":resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,"keys":len(result)}

def bench(name):
    comparison=compare(name)
    assert comparison["status"]=="PASS",comparison
    run=workloads.workload(name)
    times=[[],[]]
    for i in ([0,1,1,0] if name=="large100k" else [0,1,1,0,1,0,0,1]):
        with patch.object(ia,"_run_simulation",CANDIDATE if i else BASE):
            start=time.perf_counter()
            result=run()
            times[i].append(time.perf_counter()-start)
            del result
    return {**comparison,"baseline":times[0],"candidate":times[1],
            "speedup":float(np.median(times[0])/np.median(times[1]))}

if __name__=="__main__":
    mode=sys.argv[1]
    if mode=="measure":
        result=measure(sys.argv[2],BASE if sys.argv[3]=="base" else CANDIDATE)
        name=f"rss-{sys.argv[2]}-{sys.argv[3]}"
    elif mode=="bench":
        name=f"bench-{sys.argv[2]}"
        result=bench(sys.argv[2])
    else:
        name="contracts"
        result=[compare(n) for n in ["sparse","moderate","dense","chronic","mixed","insured","zero","negative_cap","single_batch","partial_batch","zero_events","chronic_insured","sparse_insured"]]
    os.makedirs("evidence",exist_ok=True)
    with open(f"evidence/{name}.json","w") as f: json.dump(result,f,indent=2)
    print(json.dumps(result,indent=2))
