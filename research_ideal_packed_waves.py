"""Ideal D: packed native provider arrays with full semantic groups and bounded waves.
Fixture-only, point-only, native projected mean contract. Not a production patch.
"""
import argparse
import asyncio
from collections import defaultdict, Counter
import hashlib
import json
import resource
import statistics
import subprocess
import sys
import time
import numpy as np

from physrisk.data.scenario_year_resolution import ScenarioYear
from physrisk.kernel.hazard_model import HazardEventDataResponse, HazardParameterDataResponse, HazardDataFailedResponse
from physrisk.kernel.hazards import IndicatorData, indicator_data
from physrisk.kernel.impact import ImpactKey
from physrisk.kernel.impact_distrib import EmptyImpactDistrib
from physrisk.utils.helpers import get_iterable

from research_phase5_integration import data_fixture, assets_for, models, make_hazard, SCENARIOS, YEARS
from research_ideal_consumer_lifetime import run as prior_run, WithoutCustom, PURE, group, project, projected_equal
from research_spatial_sampling import chunks

class Packed:
    """Hold existing native provider arrays, not one Response per logical request.
    Lookup creates short-lived native response for a proven fixture consumer.
    """
    def __init__(self, model, key, requests):
        self.model=model; self.key=key; self.requests=requests
        self.samples={}
        for r in requests:
            assert r.geometry is None and r.buffer is None
            self.samples.setdefault((r.latitude,r.longitude),len(self.samples))
        self.scenarios=list(dict.fromkeys(r.scenario for r in requests))
        self.years=list(dict.fromkeys(r.year for r in requests if r.scenario!="historical"))
        self.is_event=indicator_data(key[0],key[1])==IndicatorData.EVENT
        self.nan_zero=key[:2] in model._nan_is_zero
        self.nan_missing=key[:2] in model._nan_is_no_data
        self.results=None; self.calls=0
    async def read(self):
        provider=self.model.hazard_data_providers.get(self.key[0])
        if provider is not None:
            self.results=await provider.get_data(
                np.array([lon for lat,lon in self.samples]),np.array([lat for lat,lon in self.samples]),
                indicator_id=self.key[1],scenarios=self.scenarios,years=self.years,
                hint=self.requests[0].hint,buffer=None)
        self.calls+=1
    def get(self,r):
        # Mirrors current native response conversion without retaining each object.
        if self.results is None:
            return HazardDataFailedResponse(err=Exception(f"no hazard data provider for hazard type {self.key[0].__name__}"))
        result=self.results.get(ScenarioYear(r.scenario,-1 if r.scenario=="historical" else r.year))
        if result is None:return HazardDataFailedResponse(reason="no data available")
        i=self.samples[(r.latitude,r.longitude)]
        if not result.coverage_mask[i]:return HazardDataFailedResponse(reason="out of bounds")
        n=int(result.indices_length[i])
        values=result.values[i,:n]; indices=result.indices[i,:n]
        if self.is_event:
            mask=~np.isnan(values)
            p,v=indices[mask],values[mask]
            if len(p)==0:p,v=np.array([100]),np.array([0])
            return HazardEventDataResponse(p,v.astype("float64"),result.units,result.paths[i])
        if self.nan_missing and np.any(np.isnan(values)):
            return HazardDataFailedResponse(reason="unexpected nan")
        v=values.astype("float64")
        if self.nan_zero:
            v[np.isnan(v)]=0.0; v[v<0.0]=0.0
        return HazardParameterDataResponse(v,indices,result.units,result.paths[i])
    def raw_bytes(self):
        if not self.results:return 0
        return sum(v.nbytes for x in self.results.values() for v in (x.values,x.indices,x.indices_length,x.coverage_mask,x.paths))

def waves(groups,job_deps,mode):
    if mode=="packed_all":return [list(groups)]
    # Connected components of producer groups; keeps dependent inputs in same wave.
    # Pack independent components into waves of at most two groups here,
    # except an indivisible component; group-count limit is not byte budget.
    links={g:set() for g in groups}
    for deps in job_deps:
        for g in deps: links[g].update(deps-{g})
    components=[];remaining=set(groups)
    for root in groups:
        if root not in remaining:continue
        alive=[root]; found=set()
        while alive:
            g=alive.pop()
            if g in found:continue
            found.add(g); alive.extend(links[g]-found)
        remaining-=found
        components.append([g for g in groups if g in found])
    batches=[]
    for c in components:
        ix=next((i for i,b in enumerate(batches) if len(b)+len(c)<=2),None)
        if ix is None:batches.append(c[:])
        else:batches[ix].extend(c)
    assert set(g for b in batches for g in b)==set(groups)
    return batches

def packed(assets,model,selector,scenarios,years,mode):
    # Explicit fixture scope; third-party/custom models must use native fallback.
    model_assets=defaultdict(list)
    for asset in assets:
        for m in selector.vuln_models_for(asset):
            assert type(m) in PURE
            model_assets[m].append(asset)
    groups=defaultdict(list); jobs=[]; result={}
    for scenario in scenarios:
        for year in [-1] if scenario=="historical" else years:
            for m,aa in model_assets.items():
                for a in aa:
                    rs=list(get_iterable(m.get_data_requests(a,scenario=scenario,year=year)))
                    ds={group(r) for r in rs}
                    for r in rs:groups[group(r)].append(r)
                    k=ImpactKey(a,m.hazard_type,scenario,None if year==-1 else year)
                    slot=result.setdefault(k,[]); ix=len(slot);slot.append(None)
                    jobs.append((m,a,rs,ds,slot,ix))
    batches=waves(groups,[j[3] for j in jobs],mode)
    # Group -> wave and each consumer to exactly one readiness wave.
    schedule={g:i for i,b in enumerate(batches) for g in b}
    ready=defaultdict(list)
    for j in jobs:
        indexes={schedule[g] for g in j[3]}
        assert len(indexes)<=1
        ready[next(iter(indexes),0)].append(j)
    peak=0;calls=0;logical=0;materialized=0
    async def read_wave(b):
        packs={g:Packed(model,g,groups[g]) for g in b}
        await asyncio.gather(*(p.read() for p in packs.values()))
        return packs
    for i,b in enumerate(batches):
        packs=asyncio.run(read_wave(b))
        peak=max(peak,sum(p.raw_bytes() for p in packs.values()))
        calls+=sum(p.calls for p in packs.values())
        logical+=sum(len(p.requests) for p in packs.values())
        for m,a,rs,ds,slot,ix in ready[i]:
            data=[packs[group(r)].get(r) for r in rs]
            materialized+=len(data)
            slot[ix]=project(m,a,data)
        del packs
    assert all(x is not None for rows in result.values() for x in rows)
    return result,dict(raw_array_bytes_peak=peak,logical=logical,provider_calls=calls,temporary_responses=materialized,
                      retained_response_map_slots=0,waves=[[f"{g[0].__name__}/{g[1]}" for g in b] for b in batches])

def digest(out):
    h=hashlib.sha256();n=0;empty=0
    for k,rows in out.items():
        h.update(repr((k.asset.id,k.hazard_type.__name__,k.scenario,k.key_year)).encode())
        for v in rows:
            n+=1
            if isinstance(v,EmptyImpactDistrib):
                empty+=1; d=("empty",v.empty_reason.name)
            else:d=(v.hazard_type.__name__,v.indicator,v.impact_type.name,v.path,float(v.value).hex())
            h.update(repr(d).encode())
    return h.hexdigest(),n,empty

def run(n,mode,scenarios=SCENARIOS,years=YEARS,custom=False):
    if mode=="native" or custom:
        out,metrics=prior_run(n,"native",custom,scenarios,years)
        metrics["fallback"]=custom
    else:
        resources,entries=data_fixture(); aa=assets_for(n,False)
        h,store=make_hazard(entries,resources,"native")
        sel,_=models(False); sel=WithoutCustom(sel)
        cpu=time.process_time();wall=time.perf_counter()
        out,metrics=packed(aa,h.model,sel,scenarios,years,mode)
        metrics.update(cpu=time.process_time()-cpu,wall=time.perf_counter()-wall,
                       rss_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,**chunks(store))
    key,nrows,missing=digest(out)
    metrics.update(mode=mode,n=n,digest=key,rows=nrows,missing=missing)
    return metrics

MODES=("native","packed_all","packed_wave")
def verify():
    for scenarios,years,custom in [(SCENARIOS,YEARS,False),(["ssp585","ssp245","historical"],[2070,2040],False),(["ssp585"],[2050],False),(SCENARIOS,YEARS,True)]:
        a=[run(128,m,scenarios,years,custom) for m in MODES]
        assert len({x["digest"] for x in a})==1
        assert len({x["chunk_gets"] for x in a})==1
        print("PARITY",json.dumps(a),flush=True)

def bench(n):
    out={}
    for m in MODES:
        rows=[]
        for _ in range(3):
            p=subprocess.run([sys.executable,__file__,"--one",m,"--n",str(n)],check=True,capture_output=True,text=True)
            rows.append(json.loads(p.stdout.strip().splitlines()[-1]))
        assert len({r["digest"] for r in rows})==1
        out[m]=dict(digest=rows[0]["digest"],rows=rows[0]["rows"],missing=rows[0]["missing"],
            **{k:statistics.median(r[k] for r in rows) for k in ("cpu","wall","rss_kib","chunk_gets","unique_chunks")},trials=rows)
    assert len({x["digest"] for x in out.values()})==1
    assert len({x["chunk_gets"] for x in out.values()})==1
    print("BENCH",json.dumps(dict(n=n,**out)),flush=True)

if __name__=="__main__":
    p=argparse.ArgumentParser();p.add_argument("--one",choices=MODES);p.add_argument("--n",type=int,default=2048);p.add_argument("--bench",action="store_true")
    a=p.parse_args()
    if a.one:print(json.dumps(run(a.n,a.one)),flush=True)
    elif a.bench:bench(a.n)
    else:verify()
