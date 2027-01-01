"""D convergence: mixed sampling + native temporal/source scope + exact distribution + actual Portfolio.
Research only. Independent same-contract union reference, not incorrect upstream mixed batch.
"""
from array import array
from collections import Counter, defaultdict
import argparse, asyncio, json, resource, statistics, subprocess, sys, time
import numpy as np
import shapely
from shapely.geometry import Point, box
from physrisk.kernel.assets import Asset
from physrisk.kernel.hazard_model import HazardDataRequest
from physrisk.kernel.impact import ImpactKey, AssetImpactResult
from physrisk.kernel.impact_distrib import ImpactDistrib, EmptyImpactDistrib, EmptyReason
from physrisk.kernel.hazards import Wind
from physrisk.data.scenario_year_resolution import ScenarioYear
from physrisk.vulnerability_models.config_based_vuln_model_acute import ConfigBasedVulnerabilityModelAcute
from physrisk.vulnerability_models.config_based_vuln_model_param import ConfigBasedVulnerabilityModelParam
from physrisk.vulnerability_models.config_cdf_based_vuln_function import CDFBasedVulnerabilityFunction
from physrisk.utils.helpers import get_iterable
from research_ideal_compact_incidence import Descriptor, CompactPacked
from research_ideal_portfolio_integration import (ScopedScore, Financials, insurance, DOWNTIME, compare, compare_quantity,
    project_dist, PortfolioRiskModel, CompanyRiskMeasureCalculator, DefaultFinancialModel, aggregate_impacts)
from research_ideal_consumer_lifetime import group, CountingHazard
from research_ideal_packed_waves import waves
from research_ideal_direct_operators import prepare_raw
from research_typed_execution import eligible, execute
from research_phase5_integration import (models, assets_for, data_fixture, make_hazard, SCENARIOS, YEARS, TR, CRS,
    source_value, compare as details_compare)
from research_spatial_general import world_point,world_geometry
from research_spatial_sampling import Spec, chunks

class SamplingAcute(ConfigBasedVulnerabilityModelAcute):
    """Fixture adapter changes only requests, never numerical model computation.
    Explicit shape takes precedence. For point assets use explicitly assigned fixture model buffer.
    """
    def get_data_requests(self,asset,*,scenario,year):
        rs=super().get_data_requests(asset,scenario=scenario,year=year)
        for r in get_iterable(rs):
            if r.geometry is None:r.buffer=asset.sample_buffer
        return rs

MIXED_PURE=(SamplingAcute,ConfigBasedVulnerabilityModelParam)
class MixedSelector:
    def __init__(self,sel,custom,allow_custom):
        self.sel=sel;self.custom=custom;self.allow_custom=allow_custom;self.replacements={}
    def vuln_models_for(self,a):
        out=[]
        for m in self.sel.vuln_models_for(a):
            if type(m) is ConfigBasedVulnerabilityModelParam or (m is self.custom and self.allow_custom):
                out.append(m);continue
            if m not in self.replacements:
                self.replacements[m]=SamplingAcute(hazard_class=m.hazard_type,indicator_id=m.indicator_id,
                    impact_type=m.impact_type,selector=m.selector)
            out.append(self.replacements[m])
        return out

class SpatialDescriptor(Descriptor):
    def add(self,r):
        assert r.geometry is None or r.buffer is None
        key=(r.latitude,r.longitude,r.buffer,None if r.geometry is None else r.geometry.wkb)
        i=self.samples.setdefault(key,len(self.samples))
        pair=ScenarioYear(r.scenario,-1 if r.scenario=="historical" else r.year)
        p=self.pairs.setdefault(pair,len(self.pairs))
        self.scenarios[r.scenario]=None
        if r.scenario!="historical":self.years[r.year]=None
        assert i<2**32 and p<2**32
        return (p<<32)|i
    def seal(self):
        self.coords=np.array([(lat,lon) for lat,lon,buf,wkb in self.samples],dtype=np.float64)
        self.specs=[(buf,wkb) for lat,lon,buf,wkb in self.samples]
        self.pairs=list(self.pairs);self.samples=None
        self.scenarios=list(self.scenarios);self.years=list(self.years)

class SpatialPacked(CompactPacked):
    async def read(self):
        provider=self.model.hazard_data_providers.get(self.key[0])
        if provider is not None:
            specs=[Spec(str(i),Point(lon,lat),geometry=shapely.from_wkb(wkb) if wkb is not None else None,
                       buffer=buf,interpolation=provider._interpolation)
                   for i,((lat,lon),(buf,wkb)) in enumerate(zip(self.d.coords,self.d.specs))]
            self.results=await provider.get_data(self.d.coords[:,1],self.d.coords[:,0],
                indicator_id=self.key[1],scenarios=self.d.scenarios,years=self.d.years,
                hint=self.d.hint,sampling_specs=specs)

def compact_spatial_distribution(assets,model,selector,scenarios,years,last,chunk=128,result_factory=dict):
    # Ordered output mapping is still required. Keep only numeric job and
    # incidence columns, plus output slot references; no persistent requests.
    start=time.process_time()
    model_assets=defaultdict(list)
    for ai,a in enumerate(assets):
        for m in selector.vuln_models_for(a):
            assert type(m) in MIXED_PURE
            model_assets[m].append(ai)
    ms=list(model_assets);descs=[];gids={};deps=set()
    jm=array("I");ja=array("I");off=array("I",[0]);ig=array("I");ir=array("Q")
    slots=[];slot_ix=array("I");result=result_factory()
    for scenario in scenarios:
        for year in [-1] if scenario=="historical" else years:
            for mi,m in enumerate(ms):
                for ai in model_assets[m]:
                    a=assets[ai];rs=get_iterable(m.get_data_requests(a,scenario=scenario,year=year))
                    gs=set()
                    for r in rs:
                        g=group(r)
                        if g not in gids:gids[g]=len(descs);descs.append(SpatialDescriptor(g,r.hint))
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
    def put(row,bins,prob):
        slot,ix,m,path,curve,e,p=row
        slot[ix]=ImpactDistrib(m.hazard_type,bins,prob,hazard_indicator_id=m.indicator_id,impact_type=m.impact_type,path=list(path))
    def flush():
        for rows in pending.values():
            curve=rows[0][4]
            if type(curve) is CDFBasedVulnerabilityFunction:
                # Keep native operation order, not mathematically equivalent reassociation.
                # Portfolio tail summaries have discrete branches sensitive to rounding.
                for row in rows:
                    e,p=row[-2:]
                    matrix=curve.prob_matrix_for_indicator_bins(e)
                    put(row,curve.impact,matrix.T@p)
                    stats["native_order_cells"]+=matrix.size
                stats["cdf_rows"]+=len(rows)
            else:
                for row in rows:
                    e,p=row[-2:];b=curve.get_impact(e.copy())
                    put(row,b,np.eye(len(p)).T@p)
                    stats["native_order_cells"]+=len(p)**2
                stats["deterministic_rows"]+=len(rows)
        pending.clear()

    peak_memo=0
    async def read(b,counts):
        packs={g:SpatialPacked(model,descs[g],counts.get(g)) for g in b}
        await asyncio.gather(*(p.read() for p in packs.values()))
        return packs
    for i,b in enumerate(batches):
        counts={}
        if last:
            counts={g:Counter() for g in b}
            for j in ready[i]:
                if type(ms[jm[j]]) is SamplingAcute:
                    for k in range(off[j],off[j+1]):counts[ig[k]][ir[k]]+=1
        packs=asyncio.run(read(b,counts));n_pending=0
        for j in ready[i]:
            m=ms[jm[j]];a=assets[ja[j]];slot=slots[j];ix=slot_ix[j]
            edges=range(off[j],off[j+1])
            if type(m) is SamplingAcute:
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
            slot[ix]=project_dist(m,a,dd)
        flush()
        for p in packs.values():
            peak_memo=max(peak_memo,p.stats.pop("peak_memo",0))
            stats.update(p.stats)
            if last:assert not p.remaining and not p.memo
        del packs,counts
    assert not pending
    if result_factory is dict:
        assert all(v is not None for xs in result.values() for v in xs)
    else:
        result.seal()
    return result,dict(stats,peak_group_memo=peak_memo,plan_cpu=plan_cpu,incidence_and_coordinate_bytes=plan_bytes,
                       jobs=len(jm),edges=len(ig),distinct_samples=sum(len(d.coords) for d in descs))

class MixedRisk(PortfolioRiskModel):
    def __init__(self,*args,mode,allow_projection,**kw):
        super().__init__(*args,**kw);self.mode=mode;self.allow_projection=allow_projection;self.stats={};self.upstream_cpu=0.
    def _calculate_all_impacts(self,assets,prosp_scens,years,include_histo=False):
        t=time.process_time()
        if self.mode=="full" or not self.allow_projection:
            out=super()._calculate_all_impacts(assets,prosp_scens,years,include_histo)
            self.stats={"native_details":True,"fallback":not self.allow_projection}
        else:
            assert type(self._vulnerability_model_selector) is MixedSelector
            scenarios=list(set(["historical"]+list(prosp_scens)) if include_histo else prosp_scens)
            if self.mode=="native":
                vals,stats=execute(assets,self._hazard_model,self._vulnerability_model_selector,
                                     scenarios,years,"native_distribution",128)
            else:
                vals,stats=compact_spatial_distribution(assets,self._hazard_model.model,self._vulnerability_model_selector,
                                                scenarios,years,True)
            self.stats=dict(stats)
            out={k:[AssetImpactResult(v) for v in rows] for k,rows in vals.items()}
        self.upstream_cpu=time.process_time()-t
        return out


def build_assets(n):
    aa=assets_for(n,True)
    # Three different logical sample forms at exactly the same location.
    pt=world_point(TR,CRS,20.45,22.45)
    g=world_geometry(TR,CRS,box(18.8,20.8,22.1,24.1))
    aa[:3]=[Asset(id="0",type="a",latitude=pt.y,longitude=pt.x,sample_buffer=None),
            Asset(id="1",type="a",latitude=pt.y,longitude=pt.x,sample_buffer=700),
            Asset(id="2",type="a",wkt_geometry=g.wkt,sample_buffer=None)]
    # Reuse same logical centroid exactly, eliminating numerical centroid noise.
    # Geometry itself remains unchanged; fixture centroid mathematically same.
    aa[2].latitude=pt.y;aa[2].longitude=pt.x
    for a in aa:a.aggregation_id="region-"+str(int(a.id)%3)
    return aa

def run(aa,mode,custom=False,events=2000):
    resources,entries=data_fixture();h,store=make_hazard(entries,resources,"tiled" if mode=="tile" else "union")
    selector,c=models(True);selector=MixedSelector(selector,c,custom)
    company=CompanyRiskMeasureCalculator(n_events=events,event_batch_sz=250,insurance_provider=insurance,downtime_config=DOWNTIME)
    risk=MixedRisk(CountingHazard(h.model),selector,{Asset:ScopedScore()},company,
                    mode="compact" if mode=="tile" else mode,allow_projection=not custom)
    t=time.process_time();wall=time.perf_counter()
    out=risk.calculate_risk_measures(aa,SCENARIOS,YEARS,Financials(),include_mitigated=True)
    met=dict(cpu=time.process_time()-t,wall=time.perf_counter()-wall,impact_cpu=risk.upstream_cpu,
             rss_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,mode=mode,n=len(aa),custom_calls=c.details_calls,
             **chunks(store),stats=risk.stats)
    met.update(impact_rows=sum(len(v) for v in out[0].values()),measures=len(out[1]),quantities=sum(len(v) for v in out[2].values()))
    return out,met

def spotcheck(out):
    values=[]
    for i in range(3):
        k=next(k for k in out[0] if k.asset.id==str(i) and k.hazard_type is Wind and k.scenario=="ssp245" and k.key_year==2050)
        d=out[0][k][0].hazard_data[0]
        values.append(d.intensities)
    # Independent analytical raster values: native floor point and inclusive geometry nodes.
    point=np.array([source_value(Wind,"max_speed",b,20,22,1,0) for b in range(4)])
    geometry=np.array([source_value(Wind,"max_speed",b,22,24,1,0) for b in range(4)])
    np.testing.assert_allclose(values[0],point,rtol=0,atol=1e-12)
    np.testing.assert_allclose(values[2],geometry,rtol=0,atol=1e-12)
    assert np.all(values[1]>values[2]) and np.all(values[2]>values[0])
    print("ANALYTIC_SPOT",json.dumps([a.tolist() for a in values]),flush=True)

def verify():
    aa=build_assets(64);a,ma=run(aa,"full");spotcheck(a)
    for mode in ("native","compact","tile"):
        b,mb=run(aa,mode);report=compare(a,b)
        assert ma["chunk_gets"]==mb["chunk_gets"] and ma["unique_chunks"]==mb["unique_chunks"]
        if mode!="native":assert mb["stats"]["cdf_rows"] and mb["stats"]["deterministic_rows"] and mb["stats"]["missing_direct"]
        print("PARITY",json.dumps(dict(report=report,baseline=ma,actual=mb)),flush=True)
        if mode!="native":
            fin=DefaultFinancialModel(Financials(),DOWNTIME)
            q=aggregate_impacts(a[0],fin,"ssp585",2050,n_events=2000,event_batch_sz=250,insurance_provider=insurance,retain_event_values=True)
            r=aggregate_impacts(b[0],fin,"ssp585",2050,n_events=2000,event_batch_sz=250,insurance_provider=insurance,retain_event_values=True)
            assert set(q)==set(r) and any(v.values is not None and v.values.ndim==1 for v in q.values())
            for k,v in q.items():compare_quantity(v,r[k])
            print("FULL_EVENTS",json.dumps(dict(mode=mode,quantities=len(q))),flush=True)
    a,ma=run(aa,"full",True);b,mb=run(aa,"compact",True);report=compare(a,b)
    counts,err=details_compare(a[0],b[0],"details")
    assert mb["stats"]["fallback"] and mb["custom_calls"]==ma["custom_calls"]>0
    print("CUSTOM_DETAILS",json.dumps(dict(report=report,detail_counts=counts,err=err,baseline=ma,actual=mb)),flush=True)

def bench(n):
    aa=build_assets(n);baseline,bm=run(aa,"native")
    candidate,cm=run(aa,"compact")
    report=compare(baseline,candidate)
    assert bm["chunk_gets"]==cm["chunk_gets"] and bm["unique_chunks"]==cm["unique_chunks"]
    print("SCALE_PARITY",json.dumps(dict(report=report,baseline=bm,actual=cm)),flush=True)
    del baseline,candidate,aa
    modes=("native","compact");rows={m:[] for m in modes}
    for i in range(3):
        for m in modes[i%2:]+modes[:i%2]:
            p=subprocess.run([sys.executable,__file__,"--one",m,"--n",str(n)],capture_output=True,text=True)
            if p.returncode:raise RuntimeError(p.stdout+p.stderr)
            rows[m].append(json.loads(p.stdout.strip().splitlines()[-1]))
    for k in ("chunk_gets","unique_chunks","impact_rows","measures","quantities"):
        assert len({r[k] for rr in rows.values() for r in rr})==1
    print("BENCH",json.dumps(dict(n=n,**{m:dict(**{k:statistics.median(r[k] for r in rr) for k in ("cpu","wall","impact_cpu","rss_kib","chunk_gets","impact_rows","measures","quantities")},trials=rr) for m,rr in rows.items()})),flush=True)

if __name__=="__main__":
    p=argparse.ArgumentParser();p.add_argument("--one",choices=("native","compact"));p.add_argument("--n",type=int,default=2048);p.add_argument("--bench",action="store_true")
    a=p.parse_args()
    if a.one:
        _,m=run(build_assets(a.n),a.one);print(json.dumps(m),flush=True)
    elif a.bench:bench(a.n)
    else:verify()
