"""Research D: compact integer incidence and last-consumer raw retention.
Known fixture built-ins only. Full native group/pair/sample ordering preserved.
"""
from array import array
from collections import defaultdict, Counter
import argparse, asyncio, json, resource, statistics, subprocess, sys, tempfile, time
from pathlib import Path
import numpy as np
from physrisk.kernel.assets import Asset
from physrisk.kernel.hazard_model import HazardEventDataResponse, HazardParameterDataResponse, HazardDataFailedResponse
from physrisk.kernel.hazards import IndicatorData, indicator_data
from physrisk.kernel.impact import ImpactKey
from physrisk.kernel.impact_distrib import EmptyImpactDistrib, EmptyReason
from physrisk.data.scenario_year_resolution import ScenarioYear
from physrisk.utils.helpers import get_iterable
from physrisk.vulnerability_models.config_based_vuln_model_acute import ConfigBasedVulnerabilityModelAcute
from physrisk.vulnerability_models.config_cdf_based_vuln_function import CDFBasedVulnerabilityFunction
from research_ideal_direct_operators import RawEvent, RawParam, prepare_raw, direct, encode, check
from research_ideal_consumer_lifetime import WithoutCustom, PURE, group, project, CountingHazard
from research_ideal_packed_waves import waves
from research_typed_execution import Mean, weights, eligible, execute
from research_phase5_integration import data_fixture, assets_for, models, make_hazard, SCENARIOS, YEARS
from research_spatial_sampling import chunks

class Descriptor:
    def __init__(self,key,hint):
        self.key=key;self.hint=hint;self.samples={};self.pairs={};self.scenarios={};self.years={}
    def add(self,r):
        assert r.geometry is None and r.buffer is None
        i=self.samples.setdefault((r.latitude,r.longitude),len(self.samples))
        pair=ScenarioYear(r.scenario,-1 if r.scenario=="historical" else r.year)
        p=self.pairs.setdefault(pair,len(self.pairs))
        self.scenarios[r.scenario]=None
        if r.scenario!="historical":self.years[r.year]=None
        assert i<2**32 and p<2**32
        return (p<<32)|i
    def seal(self):
        self.coords=np.array(list(self.samples),dtype=np.float64)
        self.pairs=list(self.pairs)
        self.samples=None
        self.scenarios=list(self.scenarios);self.years=list(self.years)

class CompactPacked:
    def __init__(self,model,d,remaining):
        self.model=model;self.key=d.key;self.d=d;self.remaining=remaining
        self.is_event=indicator_data(self.key[0],self.key[1])==IndicatorData.EVENT
        self.nan_zero=self.key[:2] in model._nan_is_zero
        self.nan_missing=self.key[:2] in model._nan_is_no_data
        self.results=None;self.memo={};self.stats=Counter()
    def decode(self,key):
        return self.d.pairs[key>>32],key&0xffffffff
    async def read(self):
        provider=self.model.hazard_data_providers.get(self.key[0])
        if provider is not None:
            self.results=await provider.get_data(self.d.coords[:,1],self.d.coords[:,0],
                indicator_id=self.key[1],scenarios=self.d.scenarios,years=self.d.years,
                hint=self.d.hint,buffer=None)
    def raw_idx(self, key):
        pair,i=self.decode(key)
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
        if self.remaining is None or self.remaining[key]>1:self.memo[key]=x
        self.stats['peak_memo']=max(self.stats['peak_memo'],len(self.memo))
        return x

    def get_idx(self,key):
        pair,i=self.decode(key)
        # Mirrors current native response conversion without retaining each object.
        if self.results is None:
            return HazardDataFailedResponse(err=Exception(f"no hazard data provider for hazard type {self.key[0].__name__}"))
        result=self.results.get(pair)
        if result is None:return HazardDataFailedResponse(reason="no data available")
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

    def consume(self,key):
        x=self.raw_idx(key)
        if self.remaining is not None:
            self.remaining[key]-=1
            if not self.remaining[key]:
                self.memo.pop(key,None);del self.remaining[key]
        return x

def compact(assets,model,selector,scenarios,years,last,chunk=128):
    # Ordered output mapping is still required. Keep only numeric job and
    # incidence columns, plus output slot references; no persistent requests.
    start=time.process_time()
    model_assets=defaultdict(list)
    for ai,a in enumerate(assets):
        for m in selector.vuln_models_for(a):
            assert type(m) in PURE
            model_assets[m].append(ai)
    ms=list(model_assets);descs=[];gids={};deps=set()
    jm=array("I");ja=array("I");off=array("I",[0]);ig=array("I");ir=array("Q")
    slots=[];slot_ix=array("I");result={}
    for scenario in scenarios:
        for year in [-1] if scenario=="historical" else years:
            for mi,m in enumerate(ms):
                for ai in model_assets[m]:
                    a=assets[ai];rs=get_iterable(m.get_data_requests(a,scenario=scenario,year=year))
                    gs=set()
                    for r in rs:
                        g=group(r)
                        if g not in gids:gids[g]=len(descs);descs.append(Descriptor(g,r.hint))
                        gi=gids[g];ig.append(gi);ir.append(descs[gi].add(r));gs.add(gi)
                    deps.add(tuple(sorted(gs)))
                    jm.append(mi);ja.append(ai);off.append(len(ig))
                    k=ImpactKey(a,m.hazard_type,scenario,None if year==-1 else year)
                    slot=result.setdefault(k,[]);slots.append(slot);slot_ix.append(len(slot));slot.append(None)
    # Same group graph and group order as object-based scheduler.
    batches=waves(dict.fromkeys(range(len(descs))),[set(x) for x in deps],"packed_wave")
    schedule={g:i for i,b in enumerate(batches) for g in b}
    ready=[array("I") for b in batches]
    for j in range(len(jm)):
        gids_j={schedule[ig[k]] for k in range(off[j],off[j+1])};assert len(gids_j)<=1
        ready[next(iter(gids_j),0)].append(j)
    for d in descs:d.seal()
    plan_cpu=time.process_time()-start
    plan_bytes=sum(len(a)*a.itemsize for a in (jm,ja,off,ig,ir,slot_ix,*ready))
    plan_bytes+=sum(d.coords.nbytes for d in descs)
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

    peak_memo=0
    async def read(b,counts):
        packs={g:CompactPacked(model,descs[g],counts.get(g)) for g in b}
        await asyncio.gather(*(p.read() for p in packs.values()))
        return packs
    for i,b in enumerate(batches):
        counts={}
        if last:
            counts={g:Counter() for g in b}
            for j in ready[i]:
                if type(ms[jm[j]]) is ConfigBasedVulnerabilityModelAcute:
                    for k in range(off[j],off[j+1]):counts[ig[k]][ir[k]]+=1
        packs=asyncio.run(read(b,counts));n_pending=0
        for j in ready[i]:
            m=ms[jm[j]];a=assets[ja[j]];slot=slots[j];ix=slot_ix[j]
            edges=range(off[j],off[j+1])
            if type(m) is ConfigBasedVulnerabilityModelAcute:
                data=[packs[ig[k]].consume(ir[k]) for k in edges]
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
            dd=[packs[ig[k]].get_idx(ir[k]) for k in edges]
            stats["native_response_objects"]+=len(dd);stats["native_rows"]+=1
            slot[ix]=project(m,a,dd)
        flush()
        for p in packs.values():
            peak_memo=max(peak_memo,p.stats.pop("peak_memo",0))
            stats.update(p.stats)
            if last:assert not p.remaining and not p.memo
        del packs,counts
    assert not pending and all(v is not None for xs in result.values() for v in xs)
    return result,dict(stats,peak_group_memo=peak_memo,plan_cpu=plan_cpu,incidence_and_coordinate_bytes=plan_bytes,
                       jobs=len(jm),edges=len(ig),distinct_samples=sum(len(d.coords) for d in descs))

def fixture(n,layout):
    aa=assets_for(n,False)
    # Subpixel perturbation preserves local regions but ensures distinct exact
    # coordinate pairs even if native cells overlap. No change to raster data.
    if layout=="unique":
        aa=[Asset(id=a.id,type="a" if i%2==0 else "b",latitude=a.latitude,
                  longitude=a.longitude+(i+1)*1e-11) for i,a in enumerate(aa)]
        assert len({(a.latitude,a.longitude) for a in aa})==n
    return aa

MODES=("native","direct","compact","compact_last")
def run(n,mode,layout,scenarios=SCENARIOS,years=YEARS,custom=False):
    resources,entries=data_fixture();aa=fixture(n,layout)
    h,store=make_hazard(entries,resources,"native");sel,c=models(False)
    if not custom:sel=WithoutCustom(sel)
    hazard=CountingHazard(h.model)
    cpu=time.process_time();wall=time.perf_counter()
    if mode=="native" or custom:
        out,_=execute(aa,hazard,sel,scenarios,years,"native_mean",64)
        met=dict(fallback=custom,logical=hazard.logical,custom_calls=c.details_calls)
    elif mode=="direct":out,met=direct(aa,h.model,sel,scenarios,years)
    else:out,met=compact(aa,h.model,sel,scenarios,years,mode=="compact_last")
    met.update(cpu=time.process_time()-cpu,wall=time.perf_counter()-wall,
               rss_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,**chunks(store))
    digest,vals=encode(out)
    met.update(mode=mode,layout=layout,n=n,meta_digest=digest,rows=len(vals),missing=int(np.isnan(vals).sum()))
    return vals,met

def verify():
    for layout in ("repeated","unique"):
        for scenarios,years,custom in [(SCENARIOS,YEARS,False),(["ssp585","ssp245","historical"],[2070,2040],False),(["ssp585"],[2050],False),(SCENARIOS,YEARS,True)]:
            a,ma=run(128,"native",layout,scenarios,years,custom);results=[ma]
            for mode in MODES[1:]:
                b,mb=run(128,mode,layout,scenarios,years,custom)
                mb["max_error"]=check(a,b,ma,mb);results.append(mb)
            if not custom:
                assert results[-1]["cdf_rows"]>0 and results[-1]["deterministic_rows"]>0
                for k in ("logical_raw","normalized_rows","raw_reused","native_response_objects"):
                    assert len({x.get(k,0) for x in results[1:]})==1,(k,results)
                if layout=="unique":assert results[-1].get("raw_reused",0)==0
                assert results[-1]["peak_group_memo"]<=results[-2]["peak_group_memo"]
            print("PARITY",json.dumps(results),flush=True)

def bench(n,layout):
    rows={m:[] for m in MODES};base=None;base_m=None
    with tempfile.TemporaryDirectory() as tmp:
        for i in range(3):
            for m in MODES[i:]+MODES[:i]:
                target=str(Path(tmp)/f"{m}-{i}.npy")
                p=subprocess.run([sys.executable,__file__,"--one",m,"--n",str(n),"--layout",layout,"--output",target],capture_output=True,text=True)
                if p.returncode:raise RuntimeError(p.stdout+p.stderr)
                met=json.loads(p.stdout.strip().splitlines()[-1]);vals=np.load(target)
                if base is None:base=vals;base_m=met
                met["max_error"]=check(base,vals,base_m,met);rows[m].append(met)
    out={m:dict(rows=r[0]["rows"],missing=r[0]["missing"],max_error=max(t["max_error"] for t in r),
                **{k:statistics.median(t[k] for t in r) for k in ("cpu","wall","rss_kib","chunk_gets","unique_chunks")},trials=r) for m,r in rows.items()}
    print("BENCH",json.dumps(dict(n=n,layout=layout,**out)),flush=True)

if __name__=="__main__":
    p=argparse.ArgumentParser();p.add_argument("--one",choices=MODES);p.add_argument("--n",type=int,default=2048);p.add_argument("--layout",choices=("repeated","unique"),default="repeated");p.add_argument("--output");p.add_argument("--bench",action="store_true")
    a=p.parse_args()
    if a.one:
        vals,met=run(a.n,a.one,a.layout)
        if a.output:np.save(a.output,vals)
        print(json.dumps(met),flush=True)
    elif a.bench:bench(a.n,a.layout)
    else:verify()
