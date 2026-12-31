"""Ideal D: true incremental native Zarr-to-projected-impact dependency execution.
Research-only, no production changes. Whole native hazard groups retained.
"""
import argparse
from collections import defaultdict, Counter
import json
import resource
import statistics
import subprocess
import sys
import time
from types import SimpleNamespace
import numpy as np

from physrisk.kernel.hazard_model import HazardDataFailedResponse, HazardModel
from physrisk.data.pregenerated_hazard_model import ZarrHazardModel
from physrisk.kernel.impact import calculate_impacts, ImpactKey
from physrisk.kernel.impact_distrib import EmptyImpactDistrib, EmptyReason
from physrisk.kernel.vulnerability_model import VulnerabilityModelAcuteBase
from physrisk.kernel.assets import Asset
from physrisk.utils.helpers import get_iterable
from physrisk.vulnerability_models.config_based_vuln_model_acute import ConfigBasedVulnerabilityModelAcute
from physrisk.vulnerability_models.config_based_vuln_model_param import ConfigBasedVulnerabilityModelParam
from physrisk.vulnerability_models.impact_function_selector import ConfigBasedImpactFunctionSelector
from research_phase5_integration import data_fixture, assets_for, models, make_hazard, compare, SCENARIOS, YEARS
from research_typed_execution import execute, mean_result
from research_spatial_sampling import chunks

PURE=(ConfigBasedVulnerabilityModelAcute,ConfigBasedVulnerabilityModelParam)

class CountingHazard(HazardModel):
    def __init__(self,model):
        self.model=model; self.calls=0; self.max_returned=0; self.logical=0
    def get_hazard_data(self,requests):
        self.calls+=1; self.logical+=len(requests)
        result=self.model.get_hazard_data(requests)
        self.max_returned=max(self.max_returned,len(result))
        return result

class WithoutCustom:
    def __init__(self,selector): self.selector=selector
    def vuln_models_for(self,asset):
        return [m for m in self.selector.vuln_models_for(asset) if type(m) in PURE]

def group(r):
    return (r.hazard_type,r.indicator_id,r.hint.group_key() if r.hint is not None else None)

def project(model,asset,data):
    try:
        if any(isinstance(d,HazardDataFailedResponse) for d in data):
            return EmptyImpactDistrib(EmptyReason.NO_DATA)
        v=model.get_impact_details(asset,data)[0] if isinstance(model,VulnerabilityModelAcuteBase) else model.get_impact(asset,data)
        return mean_result(v)
    except Exception:
        return EmptyImpactDistrib(EmptyReason.EXCEPTION)

def stream(assets,hazard,selector,scenarios,years,*,allow_fixture_pure=False):
    # Opt-in ONLY for known research fixtures; arbitrary callbacks and models
    # can observe ordering and exceptions. No universal production purity claim.
    if not allow_fixture_pure or type(selector) is not WithoutCustom or type(hazard.model) is not ZarrHazardModel or any(type(a) is not Asset for a in assets):
        out,_=execute(assets,hazard,selector,scenarios,years,"native_mean",64)
        return out,dict(fallback=True,peak_response_slots=hazard.max_returned)
    model_assets=defaultdict(list)
    for a in assets:
        for m in selector.vuln_models_for(a):
            assert type(m) in PURE and type(m.selector) is ConfigBasedImpactFunctionSelector
            model_assets[m].append(a)
    groups=defaultdict(list)
    waiting=defaultdict(list)
    users=Counter()
    jobs=[]; results={}
    # This discovery order matches the native request construction and result order.
    for scenario in scenarios:
        for year in [-1] if scenario=="historical" else years:
            for model,aa in model_assets.items():
                for a in aa:
                    requests=list(get_iterable(model.get_data_requests(a,scenario=scenario,year=year)))
                    dependencies=set()
                    for r in requests:
                        g=group(r); groups[g].append(r); dependencies.add(g); users[r]+=1
                    k=ImpactKey(a,model.hazard_type,scenario,None if year==-1 else year)
                    slot=results.setdefault(k,[]); ix=len(slot); slot.append(None)
                    j=len(jobs); jobs.append([model,a,requests,slot,ix,len(dependencies)])
                    for g in dependencies: waiting[g].append(j)
    live={}; peak=0; evaluated=0; steps=[]
    def run(j):
        nonlocal evaluated
        model,a,requests,slot,ix,remaining=jobs[j]
        assert remaining==0
        data=[live[r] for r in requests]
        slot[ix]=project(model,a,data)
        for r in requests:
            users[r]-=1
            if users[r]==0: del live[r]; del users[r]
        evaluated+=1
    for j,job in enumerate(jobs):
        if job[-1]==0: run(j)
    # Do not split a native semantic group. Existing provider keeps ownership
    # and global extrapolation predicate scope; cross-group concurrency is
    # intentionally traded off here, before any more complex wave scheduler.
    for g,requests in groups.items():
        response=hazard.get_hazard_data(requests)
        assert set(response)==set(requests)
        live.update(response)
        del response
        peak=max(peak,len(live))
        for j in waiting[g]:
            jobs[j][-1]-=1
            if jobs[j][-1]==0: run(j)
        steps.append([g[0].__name__,g[1],len(requests),len(live),evaluated])
    assert not live and not users and evaluated==len(jobs)
    assert all(v is not None for vs in results.values() for v in vs)
    return results,dict(fallback=False,peak_response_slots=peak,logical_groups=len(groups),evaluated=evaluated,steps=steps)

def projected_equal(a,b):
    assert list(a)==list(b)
    n=0; failures=0
    for k,rows in a.items():
        assert len(rows)==len(b[k])
        for x,y in zip(rows,b[k]):
            assert type(x) is type(y)
            if isinstance(x,EmptyImpactDistrib):
                assert x.empty_reason==y.empty_reason; failures+=1
            else:
                assert (x.hazard_type,x.indicator,x.impact_type,x.path)==(y.hazard_type,y.indicator,y.impact_type,y.path)
                np.testing.assert_equal(x.value,y.value)
            n+=1
    return n,failures

def run(n,mode,custom=False,scenarios=SCENARIOS,years=YEARS):
    resources,entries=data_fixture()
    aa=assets_for(n,False)
    original,store=make_hazard(entries,resources,"native")
    hazard=CountingHazard(original.model)
    sel,c=models(False)
    if not custom: sel=WithoutCustom(sel)
    t=time.perf_counter(); cpu=time.process_time()
    if mode=="stream":
        out,stats=stream(aa,hazard,sel,scenarios,years,allow_fixture_pure=True)
    elif mode=="details":
        out=calculate_impacts(aa,hazard,sel,scenarios=scenarios,years=years); stats={}
    else:
        out,_=execute(aa,hazard,sel,scenarios,years,"native_mean",64)
        stats=dict(peak_response_slots=hazard.max_returned)
    return out,dict(mode=mode,n=n,cpu=time.process_time()-cpu,wall=time.perf_counter()-t,
        rss_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,calls=hazard.calls,logical=hazard.logical,
        custom_calls=c.details_calls,**chunks(store),**stats)

def verify():
    for scenarios,years in [(SCENARIOS,YEARS),(["ssp585","ssp245","historical"],[2070,2040]),(["ssp585"],[2050])]:
        a,base=run(128,"native",False,scenarios,years)
        b,planned=run(128,"stream",False,scenarios,years)
        # ImpactKey asset identities differ across independent runs; fixture
        # IDs are unique, so remap by identity-independent stable output tuple.
        def keymap(out): return {(k.asset.id,k.hazard_type,k.scenario,k.key_year):v for k,v in out.items()}
        rows,fail=projected_equal(keymap(a),keymap(b))
        assert base["logical"]==planned["logical"]
        assert base["chunk_gets"]==planned["chunk_gets"] and base["unique_chunks"]==planned["unique_chunks"]
        assert planned["peak_response_slots"]<base["peak_response_slots"]
        print("PARITY",json.dumps(dict(rows=rows,missing=fail,base=base,planned=planned)),flush=True)
    a,base=run(128,"native",True); b,planned=run(128,"stream",True)
    rows,fail=projected_equal(keymap(a),keymap(b))
    assert planned["fallback"] and planned["calls"]==base["calls"]==1
    assert planned["custom_calls"]==base["custom_calls"]>0
    print("CUSTOM_FALLBACK",json.dumps(dict(rows=rows,missing=fail,base=base,planned=planned)),flush=True)

def bench(n):
    out={}
    for mode in ("native","stream"):
        rows=[]
        for _ in range(3):
            p=subprocess.run([sys.executable,__file__,"--one",mode,"--n",str(n)],check=True,capture_output=True,text=True)
            rows.append(json.loads(p.stdout.strip().splitlines()[-1]))
        assert all(r["logical"]==rows[0]["logical"] for r in rows)
        out[mode]={k:statistics.median(r[k] for r in rows) for k in ("cpu","wall","rss_kib","peak_response_slots","chunk_gets","unique_chunks","calls")}
        out[mode]["trials"]=rows
    assert out["native"]["chunk_gets"]==out["stream"]["chunk_gets"]
    print("BENCH",json.dumps(dict(n=n,**out)),flush=True)

if __name__=="__main__":
    p=argparse.ArgumentParser();p.add_argument("--one",choices=("native","stream"));p.add_argument("--n",type=int,default=2048);p.add_argument("--bench",action="store_true")
    args=p.parse_args()
    if args.one: _,m=run(args.n,args.one);print(json.dumps(m),flush=True)
    elif args.bench: bench(args.n)
    else: verify()
