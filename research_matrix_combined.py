"""Final research decision matrix: combine proven mechanisms in native API."""
import argparse
from collections import defaultdict
from contextlib import contextmanager
import functools
import json
from pathlib import Path
import statistics
import subprocess
import sys
import time
from unittest.mock import patch
import numpy as np
import research_request_plan as p5
import research_matrix_fused as p4
from physrisk.risk_models.portfolio_risk_model import FinancialDataStore
from physrisk.kernel.financial_model import DefaultFinancialModel

base=p5.base
ia=p5.ia
NATIVE=ia._run_simulation
KERNEL=base.compile_variant(p4.fused,[
    ("type(financial_model.data_provider) is not EqualDistributionFinancialDataProvider",
     "type(financial_model.data_provider) not in (EqualDistributionFinancialDataProvider, FinancialDataStore)"),
    ("tiv=np.array([asset_tiv[a] for a in acute])","tiv=np.array([asset_tiv[a] for a in acute],dtype=np.float64)"),
    ("revenue=np.array([asset_revenue[a] for a in acute])","revenue=np.array([asset_revenue[a] for a in acute],dtype=np.float64)")
],{"FinancialDataStore":FinancialDataStore})

def guard(inputs,financial_model,asset_tiv,asset_revenue,**kwargs):
    # Variable finance coefficients are the same pre-read values used by the
    # native linear financial model. No change to quantiles, RNG or score logic.
    if (type(financial_model) is not DefaultFinancialModel
        or type(financial_model.data_provider) is not FinancialDataStore
        or financial_model.downtime_config.models or kwargs.get("insurance_provider") is not None
        or not all(np.isfinite(v) and v>=0 for v in asset_tiv.values())
        or not all(np.isfinite(v) and v>=0 for v in asset_revenue.values())
        or not all(np.isfinite(v).all() for v in inputs.chronic_impacts_sorted.values())):
        p4.COUNTS["guard_fallback"]+=1
        return NATIVE(inputs,financial_model,asset_tiv,asset_revenue,**kwargs)
    return KERNEL(inputs,financial_model,asset_tiv,asset_revenue,**kwargs)

@contextmanager
def scope(req,calc,mode):
    with p5.scope(req,calc,"baseline" if mode=="baseline" else "planned") as plan:
        if mode=="combined" and plan.enabled:
            with patch.object(ia,"_run_simulation",functools.partial(p5.timed,"_run_simulation",guard)):
                yield plan
        else:
            yield plan

def build(case,n,events):
    fn=base.compile_variant(p5.build,[
        ("kwargs=dict(n_events=4096,event_batch_sz=256)","kwargs=dict(n_events=EVENTS,event_batch_sz=256)")
    ],{"scope":scope,"EVENTS":events})
    run=fn(case,n)
    def wrapped(mode):
        p4.COUNTS.clear(); p4.STAGES.clear()
        doc,meta=run(mode)
        meta.update(kernel=dict(p4.COUNTS),kernel_stages=dict(p4.STAGES))
        assert ia._run_simulation is NATIVE
        return doc,meta
    return wrapped

def verify(case,n,events):
    run=build(case,n,events)
    ref,b=run("baseline")
    val,c=run("combined")
    err=base.compare(base.canonical(ref),base.canonical(val))
    assert ref["portfolio_impacts"] and ref["risk_measures"]
    assert any((v.get("impact_mean") or 0)>0 for v in ref["portfolio_impacts"])
    if case in ("insured","custom"):
        assert not c["plan"]["enabled"] and not c["kernel"] and not c["counts"],c
        if case=="insured": assert any(v["key"]["mitigated"] for v in ref["portfolio_impacts"])
    else:
        assert c["kernel"].get("hazard_event_pairs",0)>0,c
        assert not c["kernel"].get("simulation_fallback",0) and not c["kernel"].get("guard_fallback",0),c
        assert c["counts"].get("released_bytes",0)>0,c
        assert all(v["bytes"]==0 for v in c["live"] if v["stage"]=="after_scores"),c
        if case=="summary": assert c["counts"].get("skipped_drill",0)>0,c
        if case=="mean": assert c["counts"].get("damage_mean",0)>0 and not c["counts"].get("damage_rp"),c
        if case=="rp": assert c["counts"].get("damage_rp",0)>0 and c["counts"].get("damage_semi",0)>0,c
        if case=="mixed": assert not c["counts"].get("selective_drill",0),c
    return dict(case=case,assets=n,events=events,error=err,portfolio_keys=len(ref["portfolio_impacts"]),baseline=b,combined=c)

def main(a):
    if a.case=="compat":
        for case in ("rp","mixed","insured","custom"):
            j=verify(case,a.assets,a.events)
            print("RESULT "+json.dumps(j),flush=True)
            a.out.mkdir(parents=True,exist_ok=True)
            (a.out/f"compat-{case}.json").write_text(json.dumps(j,indent=2))
        return
    if a.measure:
        # Explicit first-compile/cache-load cost measured independently; whole
        # process HWM includes it. Same worker environment per comparison.
        t=time.process_time(); w=time.perf_counter()
        if a.measure=="combined": p4.init_jit()
        init=time.process_time()-t; init_wall=time.perf_counter()-w
        run=build(a.case,a.assets,a.events)
        t=time.process_time(); w=time.perf_counter()
        doc,meta=run(a.measure)
        print("MEASURE "+json.dumps(dict(cpu=time.process_time()-t,wall=time.perf_counter()-w,
            init_cpu=init,init_wall=init_wall,rss_kib=base.hwm(),**meta)),flush=True)
        return
    # Measure independent subprocesses before verification warms the cache.
    results=defaultdict(list)
    if a.planner_control:
        modes=("baseline","planned","combined","combined","planned","baseline","planned","baseline","combined")
    else:
        modes=("baseline","combined","combined","baseline","baseline","combined")
    for mode in modes:
        proc=subprocess.run([sys.executable,__file__,"--case",a.case,"--assets",str(a.assets),"--events",str(a.events),"--measure",mode],capture_output=True,text=True)
        if proc.returncode: print(proc.stdout,proc.stderr);proc.check_returncode()
        j=json.loads(next(l[8:] for l in proc.stdout.splitlines() if l.startswith("MEASURE ")))
        results[mode].append(j)
        print("TRIAL "+json.dumps(dict(mode=mode,**j)),flush=True)
    evidence=verify(a.case,a.assets,a.events)
    med={k:{m:statistics.median(i[m] for i in v) for m in ("cpu","wall","rss_kib","init_cpu","init_wall")} for k,v in results.items()}
    stages={k:{s:statistics.median(i["stages"].get(s,0) for i in v) for s in v[0]["stages"]} for k,v in results.items()}
    report=dict(median=med,stages=stages,runs=results,**evidence)
    print("RESULT "+json.dumps(report),flush=True)
    a.out.mkdir(parents=True,exist_ok=True)
    (a.out/f"{a.case}-{a.assets}-{a.events}.json").write_text(json.dumps(report,indent=2))

if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("--case",choices=("summary","mean","compat"),required=True)
    p.add_argument("--assets",type=int,required=True)
    p.add_argument("--events",type=int,default=4096)
    p.add_argument("--measure",choices=("baseline","planned","combined"))
    p.add_argument("--planner-control",action="store_true")
    p.add_argument("--out",type=Path,default=Path("evidence"))
    main(p.parse_args())
