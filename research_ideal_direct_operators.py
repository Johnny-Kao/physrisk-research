"""D: shared packed hazard rows + prior algebraic mean operator.
Research fixture only. No upstream production patch.
"""
import argparse, asyncio, hashlib, inspect, json, resource, statistics, subprocess, sys, tempfile, textwrap, time
from pathlib import Path
from collections import defaultdict, Counter
from typing import NamedTuple
import numpy as np
from physrisk.kernel.impact import ImpactKey
from physrisk.kernel.impact_distrib import EmptyImpactDistrib, EmptyReason
from physrisk.data.scenario_year_resolution import ScenarioYear
from physrisk.utils.helpers import get_iterable
from physrisk.vulnerability_models.config_based_vuln_model_acute import ConfigBasedVulnerabilityModelAcute
from physrisk.vulnerability_models.config_based_impact_curves import PiecewiseLinearImpactCurve
from physrisk.vulnerability_models.config_cdf_based_vuln_function import CDFBasedVulnerabilityFunction
from research_typed_execution import Mean, weights, eligible
from research_phase5_integration import data_fixture, assets_for, models, make_hazard, SCENARIOS, YEARS
from research_ideal_consumer_lifetime import run as native_run, WithoutCustom, PURE, group, project
from research_ideal_packed_waves import Packed, waves, packed
from research_spatial_sampling import chunks

class RawEvent(NamedTuple):
    return_periods: np.ndarray
    intensities: np.ndarray
    units: str
    path: str

class RawParam(NamedTuple):
    parameters: np.ndarray
    param_defns: np.ndarray
    units: str
    path: str
    @property
    def parameter(self):return self.parameters[0]

# Research-only reuse of exact pinned native arithmetic before conditional
# matrix materialization. Change only nominal input type assertions to the
# validated packed record types. Same curve selection, SOP and unit logic.
method=ConfigBasedVulnerabilityModelAcute.get_distributions
src=textwrap.dedent(inspect.getsource(method))
marker="    if isinstance(curve, ImpactCurve):"
assert src.count(marker)==1
src=src.split(marker)[0].replace("def get_distributions(", "def prepare_raw(")
assert src.count("return EmptyVulnerabilityDistrib(), EmptyHazardEventDistrib()")==1
src=src.replace("return EmptyVulnerabilityDistrib(), EmptyHazardEventDistrib()", "return None")
src+="    return curve, indicator_bin_edges, probabilities\n"
ns=dict(method.__globals__)
ns.update(HazardEventDataResponse=RawEvent,HazardParameterDataResponse=RawParam)
exec(compile(src,"<native-preprocessor-packed-records>","exec"),ns)
prepare_raw=ns["prepare_raw"]

class DirectPacked(Packed):
    def __init__(self,*a,**kw):
        super().__init__(*a,**kw);self.memo={};self.stats=Counter()
    def raw(self,r):
        pair=ScenarioYear(r.scenario,-1 if r.scenario=="historical" else r.year)
        i=self.samples[(r.latitude,r.longitude)]
        key=(pair,i)
        self.stats["logical_raw"]+=1
        if key in self.memo:
            self.stats["raw_reused"]+=1;return self.memo[key]
        self.stats["normalized_rows"]+=1
        result=None if self.results is None else self.results.get(pair)
        x=None
        if result is not None and result.coverage_mask[i]:
            n=int(result.indices_length[i]);v=result.values[i,:n];ix=result.indices[i,:n]
            if self.is_event:
                mask=~np.isnan(v);p,z=ix[mask],v[mask]
                if len(p)==0:p,z=np.array([100]),np.array([0])
                z=z.astype("float64");p.flags.writeable=False;z.flags.writeable=False
                x=RawEvent(p,z,result.units,result.paths[i])
            elif not(self.nan_missing and np.any(np.isnan(v))):
                z=v.astype("float64");p=ix.copy()
                if self.nan_zero:z[np.isnan(z)]=0.;z[z<0.]=0.
                p.flags.writeable=False;z.flags.writeable=False
                x=RawParam(z,p,result.units,result.paths[i])
        self.memo[key]=x
        return x

def direct(assets,model,selector,scenarios,years,chunk=128):
    model_assets=defaultdict(list)
    for a in assets:
        for m in selector.vuln_models_for(a):
            assert type(m) in PURE
            model_assets[m].append(a)
    groups=defaultdict(list);jobs=[];result={}
    for scenario in scenarios:
        for year in [-1] if scenario=="historical" else years:
            for m,aa in model_assets.items():
                for a in aa:
                    rs=list(get_iterable(m.get_data_requests(a,scenario=scenario,year=year)))
                    ds={group(r) for r in rs}
                    for r in rs:groups[group(r)].append(r)
                    k=ImpactKey(a,m.hazard_type,scenario,None if year==-1 else year)
                    slot=result.setdefault(k,[]);ix=len(slot);slot.append(None)
                    jobs.append((m,a,rs,ds,slot,ix))
    batches=waves(groups,[j[3] for j in jobs],"packed_wave")
    schedule={g:i for i,b in enumerate(batches) for g in b}
    ready=defaultdict(list)
    for j in jobs:
        ids={schedule[g] for g in j[3]};assert len(ids)<=1
        ready[next(iter(ids),0)].append(j)
    stats=Counter();pending=defaultdict(list)
    def put(row,value):
        slot,ix,m,path,curve,e,p=row
        slot[ix]=Mean(m.hazard_type,m.indicator_id,m.impact_type,path,float(value))
    def flush():
        for rows in pending.values():
            curve=rows[0][4]
            if type(curve) is CDFBasedVulnerabilityFunction:
                e=np.stack([r[5] for r in rows]);p=np.stack([r[6] for r in rows])
                w=weights(curve,e,p);op=np.diff(curve.cdf,axis=1)
                vals=w@(op@((curve.impact[:-1]+curve.impact[1:])*.5))
                for row,v in zip(rows,vals):put(row,v)
                stats["cdf_rows"]+=len(rows)
                stats["avoided_conditional_cells"]+=len(rows)*p.shape[1]*op.shape[1]
            else:
                for row in rows:
                    e,p=row[-2:];b=curve.get_impact(e.copy())
                    put(row,np.sum((b[:-1]+b[1:])*p/2))
                    stats["avoided_conditional_cells"]+=len(p)**2
                stats["deterministic_rows"]+=len(rows)
        pending.clear()
    async def read(b):
        packs={g:DirectPacked(model,g,groups[g]) for g in b}
        await asyncio.gather(*(p.read() for p in packs.values()))
        return packs
    for i,b in enumerate(batches):
        packs=asyncio.run(read(b));n_pending=0
        for m,a,rs,ds,slot,ix in ready[i]:
            if type(m) is ConfigBasedVulnerabilityModelAcute:
                data=[packs[group(r)].raw(r) for r in rs]
                if any(d is None for d in data):
                    slot[ix]=EmptyImpactDistrib(EmptyReason.NO_DATA);stats["missing_direct"]+=1;continue
                try:
                    prep=prepare_raw(m,a,data)
                    if prep is not None and eligible(*prep):
                        curve,e,p=prep
                        pending[(id(curve),len(p))].append((slot,ix,m,tuple(d.path for d in data),curve,e,p))
                        n_pending+=1
                        if n_pending>=chunk:flush();n_pending=0
                        continue
                except Exception:
                    stats["raw_prepare_fallback"]+=1
            # Preserve unproven parameter/chronic or exceptional native path.
            dd=[packs[group(r)].get(r) for r in rs]
            stats["native_response_objects"]+=len(dd)
            stats["native_rows"]+=1
            slot[ix]=project(m,a,dd)
        flush()
        for p in packs.values():stats.update(p.stats)
        del packs
    assert not pending and all(v is not None for xs in result.values() for v in xs)
    return result,dict(stats)

def encode(out):
    h=hashlib.sha256();vals=[]
    for k,rows in out.items():
        h.update(repr((k.asset.id,k.hazard_type.__name__,k.scenario,k.key_year)).encode())
        for v in rows:
            if isinstance(v,EmptyImpactDistrib):
                h.update(repr(("empty",v.empty_reason.name)).encode());vals.append(np.nan)
            else:
                h.update(repr((v.hazard_type.__name__,v.indicator,v.impact_type.name,v.path)).encode())
                vals.append(v.value)
    return h.hexdigest(),np.array(vals,dtype=np.float64)

def run(n,mode,scenarios=SCENARIOS,years=YEARS,custom=False):
    if mode=="native" or custom:
        out,metrics=native_run(n,"native",custom,scenarios,years)
        metrics["fallback"]=custom
    else:
        resources,entries=data_fixture();aa=assets_for(n,False)
        h,store=make_hazard(entries,resources,"native")
        sel,_=models(False);sel=WithoutCustom(sel)
        cpu=time.process_time();wall=time.perf_counter()
        if mode=="packed":out,metrics=packed(aa,h.model,sel,scenarios,years,"packed_wave")
        else:out,metrics=direct(aa,h.model,sel,scenarios,years)
        metrics.update(cpu=time.process_time()-cpu,wall=time.perf_counter()-wall,
                       rss_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,**chunks(store))
    digest,vals=encode(out)
    metrics.update(mode=mode,n=n,meta_digest=digest,rows=len(vals),missing=int(np.isnan(vals).sum()))
    return vals,metrics

def check(base,actual,m0,m1):
    assert m0["meta_digest"]==m1["meta_digest"]
    assert m0["chunk_gets"]==m1["chunk_gets"] and m0["unique_chunks"]==m1["unique_chunks"]
    np.testing.assert_allclose(actual,base,rtol=1e-11,atol=2e-14,equal_nan=True)
    good=np.isfinite(base)&np.isfinite(actual)
    return float(np.max(np.abs(actual[good]-base[good]))) if good.any() else 0.

MODES=("native","packed","direct")
def verify():
    for scenarios,years,custom in [(SCENARIOS,YEARS,False),(["ssp585","ssp245","historical"],[2070,2040],False),(["ssp585"],[2050],False),(SCENARIOS,YEARS,True)]:
        a,ma=run(128,"native",scenarios,years,custom)
        results=[ma]
        for mode in MODES[1:]:
            b,mb=run(128,mode,scenarios,years,custom);mb["max_error"]=check(a,b,ma,mb);results.append(mb)
        if not custom:assert results[-1].get("cdf_rows",0)>0 and results[-1].get("deterministic_rows",0)>0
        print("PARITY",json.dumps(results),flush=True)

def bench(n):
    out={};base=None;base_m=None
    with tempfile.TemporaryDirectory() as tmp:
        for m in MODES:
            rows=[]
            for i in range(3):
                target=str(Path(tmp)/f"{m}-{i}.npy")
                proc=subprocess.run([sys.executable,__file__,"--one",m,"--n",str(n),"--output",target],check=True,capture_output=True,text=True)
                met=json.loads(proc.stdout.strip().splitlines()[-1]);vals=np.load(target)
                if base is None:base=vals;base_m=met
                met["max_error"]=check(base,vals,base_m,met);rows.append(met)
            out[m]=dict(rows=rows[0]["rows"],missing=rows[0]["missing"],max_error=max(r["max_error"] for r in rows),
                **{k:statistics.median(r[k] for r in rows) for k in ("cpu","wall","rss_kib","chunk_gets","unique_chunks")},trials=rows)
    print("BENCH",json.dumps(dict(n=n,**out)),flush=True)

if __name__=="__main__":
    p=argparse.ArgumentParser();p.add_argument("--one",choices=MODES);p.add_argument("--n",type=int,default=2048);p.add_argument("--output");p.add_argument("--bench",action="store_true")
    a=p.parse_args()
    if a.one:
        vals,met=run(a.n,a.one)
        if a.output:np.save(a.output,vals)
        print(json.dumps(met),flush=True)
    elif a.bench:bench(a.n)
    else:verify()
