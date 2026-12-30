"""Phase 5: actual calculate_impacts + native cascade + typed projected consumers.
Research only, pinned upstream; no public API modification.
"""
import argparse
from collections import Counter
from dataclasses import dataclass
import json
import logging
import os
import resource
import statistics
import subprocess
import sys
import time

from affine import Affine
import numpy as np
from shapely.geometry import box, Point

from physrisk.api.v1.hazard_data import HazardResource, ScenarioYears
from physrisk.data.pregenerated_hazard_model import ZarrHazardModel
from physrisk.data.scenario_year_resolution import InterpolatedYearResolver
from physrisk.data.zarr_reader import ZarrReader
from physrisk.kernel.assets import Asset
from physrisk.kernel.hazard_model import HazardModel, HazardDataRequest, HazardDataFailedResponse, HazardEventDataResponse, HazardParameterDataResponse
from physrisk.kernel.hazards import Wind, RiverineInundation, ChronicHeat
from physrisk.kernel.impact import calculate_impacts, _download_data_consolidated
from physrisk.kernel.impact_distrib import ImpactDistrib, EmptyImpactDistrib, ImpactType
from physrisk.kernel.vulnerability_model import CascadingVulnerabilityModelSelector
from physrisk.utils.helpers import get_iterable
from physrisk.vulnerability_models.config_based_vuln_model_acute import ConfigBasedVulnerabilityModelAcute
from physrisk.vulnerability_models.config_based_vuln_model_param import ConfigBasedVulnerabilityModelParam
from physrisk.vulnerability_models.config_based_impact_curves import VulnerabilityConfigItem
from physrisk.vulnerability_models.impact_function_selector import ConfigBasedImpactFunctionSelector

from research_spatial_provider import ResearchModel
from research_spatial_general import make_store, general_plan, tiled_plan, world_point, world_geometry
from research_spatial_sampling import chunks
from research_typed_execution import execute

SCENARIOS=["historical","ssp245","ssp585"]
YEARS=[2040,2050]
CRS="EPSG:4326"
TR=Affine(.001,0,10.,0,-.001,45.)
SHAPE=(64,96)
KINDS=[(Wind,"max_speed","m/s",4),(RiverineInundation,"flood_depth","m",4),
       (RiverineInundation,"flood_sop","years",1),(ChronicHeat,"days_test","days/year",1)]

class ResourceSelector:
    def __init__(self,resources): self.resources=resources
    def hazard_indicators(self):
        out={}
        for h,i in self.resources: out.setdefault(h,[]).append(i)
        return out
    def get_resources(self,hazard_type,indicator_id,hint=None):
        return self.resources.get((hazard_type,indicator_id),[])

class ModelSpecificBuffer(ConfigBasedVulnerabilityModelAcute):
    """Deliberately not eligible for compiled built-in operation.
    Custom model chooses sampling independently of physical geometry.
    Override get_impact as a trap: actual calculate_impacts uses details.
    """
    def __init__(self, *args, mixed=False, **kwargs):
        super().__init__(*args,**kwargs); self.mixed=mixed
        self.details_calls=0
    def get_data_requests(self,asset,*,scenario,year):
        if not self.mixed:
            return super().get_data_requests(asset,scenario=scenario,year=year)
        return HazardDataRequest(self.hazard_type,asset.longitude,asset.latitude,
            scenario=scenario,year=year,indicator_id=self.indicator_id,
            buffer=asset.sample_buffer)
    def get_impact(self,asset,data):
        raise AssertionError("custom acute must dispatch through get_impact_details")
    def get_impact_details(self,asset,data):
        self.details_calls+=1
        impact,v,e=super().get_impact_details(asset,data)
        if isinstance(impact,EmptyImpactDistrib): return impact,v,e
        return ImpactDistrib(impact.hazard_type,impact.impact_bin_edges,
            impact.probabilities*.75,impact.hazard_indicator_id,impact.impact_type,impact.path),v,e

def models(mixed):
    items=[]
    for typ in ("a","b"):
        def add(h,i,u,x,y,impact="damage",kind=None,z=None):
            items.append(VulnerabilityConfigItem(hazard_class=h.__name__,asset_class="Asset",
                asset_identifier="type="+typ,indicator_id=i,indicator_units=u,points_x=x,
                points_y=y,points_kind=kind,points_z=z,impact_id=impact))
        add(Wind,"max_speed","m/s",[0.,30.,60.,100.],[0.,.2 if typ=="a" else .4,.75,1.],kind="beta",z=[0.,.1,.1,0.])
        add(Wind,"max_speed","m/s",[0.,100.],[0.,.7],impact="disruption")
        add(RiverineInundation,"flood_depth","m",[0.,1.,3.,5.],[0.,.1,.5,1.])
        add(ChronicHeat,"days_test","days/year",[0.,100.],[0.,.4],impact="disruption")
    sel=ConfigBasedImpactFunctionSelector(items)
    custom=ModelSpecificBuffer(hazard_class=Wind,indicator_id="max_speed",impact_type=ImpactType.disruption,selector=sel,mixed=mixed)
    ms=[ConfigBasedVulnerabilityModelAcute(hazard_class=Wind,indicator_id="max_speed",impact_type=ImpactType.damage,selector=sel),
        ConfigBasedVulnerabilityModelAcute(hazard_class=RiverineInundation,indicator_id="flood_depth",impact_type=ImpactType.damage,selector=sel),
        ConfigBasedVulnerabilityModelParam(hazard_class=ChronicHeat,indicator_id="days_test",impact_type=ImpactType.disruption,selector=sel),
        custom]
    return CascadingVulnerabilityModelSelector(CascadingVulnerabilityModelSelector.index_models(ms)),custom

def assets_for(n,mixed):
    out=[]
    for i in range(n):
        # Regions overlap x=64..95. Legacy region claims its coordinates
        # for all pairs, so unsupported SSP585 is NO_DATA in the overlap.
        x=6+((i*13)%146); y=5+((i*7)%52)
        if i%43==0: x=170
        p=world_point(TR,CRS,x+.45,y+.45)
        g=world_geometry(TR,CRS,box(x-1.2,y-1.2,x+2.1,y+2.1)) if mixed and i%3==0 else None
        # Supplying WKT sets centroid; geometry chosen symmetric around point.
        kwargs=dict(id=str(i),type="a" if i%2==0 else "b",sample_buffer=(None,60,180)[i%3])
        if g is None: a=Asset(latitude=p.y,longitude=p.x,**kwargs)
        else: a=Asset(wkt_geometry=g.wkt,**kwargs)
        out.append(a)
    return out

def source_value(h,i,b,x,y,stage,wide):
    # float32 is exact here (integer / powers-of-two); larger x/y means greater values.
    if i=="max_speed": return 15.+b*12.+x/8.+y/16.+stage*4.+wide*6.
    if i=="flood_depth": return .25+b*.5+x/128.+y/128.+stage*.25+wide*.25
    if i=="flood_sop": return 20.+0*x
    return 10.+x/8.+y/16.+stage*2.+wide*3.

def data_fixture():
    entries=[]; resources={}
    for h,i,u,bands in KINDS:
        res=[]
        for wide in (False,True):
            prefix=f"{h.__name__}/{i}/"+("wide" if wide else "regional")
            # Only wind's regional resource lacks SSP585; other hazards can resolve both.
            available={"ssp245":[2030,2050]}
            if wide or h is not Wind: available["ssp585"]=[2030,2050]
            res.append(HazardResource(hazard_type=h.__name__,indicator_id=i,path=prefix+"/{scenario}_{year}",
                scenarios=[ScenarioYears(id=s,years=ys) for s,ys in available.items()],
                units=u,indicator_model_gcm="",display_name="",description=""))
            offset=64 if wide else 0
            tr=TR*Affine.translation(offset,0)
            yy,xx=np.indices(SHAPE)
            for s,ys in available.items():
                for year in ys:
                    stage=(year-2030)//20+(2 if s=="ssp585" else 0)
                    values=np.stack([np.broadcast_to(source_value(h,i,b,xx+offset,yy,stage,int(wide)),SHAPE) for b in range(bands)]).astype(np.float32)
                    entries.append((prefix+f"/{s}_{year}",values.shape,(min(2,bands),16,16),tr,CRS,u,values))
        resources[h,i]=res
    return ResourceSelector(resources),entries

def semantic_key(r):
    return (r.hazard_type.__name__,r.indicator_id,r.scenario,-1 if r.scenario=="historical" else r.year,
            r.longitude,r.latitude,r.buffer,None if r.geometry is None else r.geometry.wkb,
            None if r.hint is None else r.hint.group_key())

class ObservedHazard(HazardModel):
    # No dedup/remapping of requests or mutable response objects. Underlying
    # reader has its own physical sharing. Metrics are per invocation.
    def __init__(self,model): self.model=model; self.calls=0; self.logical=0; self.distinct=0
    def get_hazard_data(self,requests):
        self.calls+=1; self.logical+=len(requests)
        self.distinct+=len({semantic_key(r) for r in requests})
        return self.model.get_hazard_data(requests)

def make_hazard(entries,resources,mode):
    store=make_store(entries)
    resolver=InterpolatedYearResolver(historical_year=2025)
    if mode=="native":
        model=ZarrHazardModel(resource_selector=resources,scenario_year_resolver=resolver,reader=ZarrReader(store=store))
    else:
        model=ResearchModel(resource_selector=resources,scenario_year_resolver=resolver,store=store,mode="B")
        for p in model.hazard_data_providers.values(): p.sampling_executor=general_plan if mode=="union" else tiled_plan
    return ObservedHazard(model),store

class ResponseLifetime:
    """Request identity-based liveness. No pooled mutable HazardDataResponse
    objects; never releases output-held detail; only projected results use it.
    The native discovery/download still materializes the full input set.
    """
    def __init__(self,responses,counts):
        self.responses=responses; self.counts=counts
        self.initial=len(responses); self.released=0; self.reads=0
        self.checkpoints=[]
    def __getitem__(self,request):
        value=self.responses[request]
        self.reads+=1
        self.counts[request]-=1
        if self.counts[request]==0:
            del self.responses[request]
            self.released+=1
            if self.released%max(1,self.initial//4)==0:
                self.checkpoints.append(len(self.responses))
        return value

class Plan:
    def __init__(self): self.lifetime=None
    def download(self,hazard,model_assets,scenarios,years):
        requests,responses=_download_data_consolidated(hazard,model_assets,scenarios,years)
        counts=Counter(r for reqs in requests.values() for rs in reqs.values() for r in get_iterable(rs))
        assert set(counts)==set(responses)
        self.lifetime=ResponseLifetime(responses,counts)
        return requests,self.lifetime
    def stats(self):
        l=self.lifetime
        assert l is not None and not l.responses and not any(l.counts.values()),(len(l.responses),l.counts.most_common(2))
        return dict(initial_response_slots=l.initial,released=l.released,reads=l.reads,remaining=len(l.responses),quarter_remaining=l.checkpoints)

def hazard_compare(a,b):
    assert type(a) is type(b),(type(a),type(b))
    assert (a.path,a.units)==(b.path,b.units)
    if isinstance(a,HazardDataFailedResponse):
        assert a.reason==b.reason; return
    if isinstance(a,HazardEventDataResponse):
        np.testing.assert_array_equal(a.return_periods,b.return_periods)
        np.testing.assert_allclose(a.intensities,b.intensities,rtol=0,atol=1e-12)
    else:
        np.testing.assert_equal(a.param_defns,b.param_defns)
        np.testing.assert_allclose(a.parameters,b.parameters,rtol=0,atol=1e-12)

def impact_compare(a,b,mean=False):
    if isinstance(a,EmptyImpactDistrib):
        assert isinstance(b,EmptyImpactDistrib) and a.empty_reason==b.empty_reason
        return 0.
    assert not isinstance(b,EmptyImpactDistrib)
    if mean:
        assert (a.hazard_type,a.hazard_indicator_id,a.impact_type,tuple(a.path))==(b.hazard_type,b.indicator,b.impact_type,b.path)
        np.testing.assert_allclose(a.mean_impact(),b.value,rtol=1e-11,atol=2e-14)
        return abs(a.mean_impact()-b.value)
    assert (a.hazard_type,a.hazard_indicator_id,a.impact_type,tuple(a.path))==(b.hazard_type,b.hazard_indicator_id,b.impact_type,tuple(b.path))
    np.testing.assert_array_equal(a.impact_bin_edges,b.impact_bin_edges)
    np.testing.assert_allclose(a.probabilities,b.probabilities,rtol=1e-11,atol=2e-14)
    return abs(a.mean_impact()-b.mean_impact())

def compare(ref,other,mode):
    assert list(ref)==list(other)
    counts=Counter(); err=0.
    for k,rows in ref.items():
        assert len(rows)==len(other[k])
        for row,out in zip(rows,other[k]):
            v=out.impact if mode=="details" else out
            err=max(err,impact_compare(row.impact,v,mode=="mean"))
            counts[row.impact.empty_reason.name if isinstance(row.impact,EmptyImpactDistrib) else "valid"]+=1
            if mode=="details":
                assert len(row.hazard_data)==len(out.hazard_data)
                for a,b in zip(row.hazard_data,out.hazard_data): hazard_compare(a,b)
                assert type(row.vulnerability) is type(out.vulnerability)
                assert type(row.event) is type(out.event)
                if row.event is not None and hasattr(row.event,"prob"):
                    np.testing.assert_allclose(row.event.prob,out.event.prob)
                if row.vulnerability is not None and hasattr(row.vulnerability,"prob_matrix"):
                    np.testing.assert_allclose(row.vulnerability.prob_matrix,out.vulnerability.prob_matrix)
    return counts,err

def get_run(assets,resources,entries,mixed,spatial,mode,chunk=64):
    hazard,store=make_hazard(entries,resources,spatial)
    sel,custom=models(mixed); plan=Plan()
    t=time.perf_counter(); cpu=time.process_time()
    if mode=="details":
        out=calculate_impacts(assets,hazard,sel,scenarios=SCENARIOS,years=YEARS); stats={}
    else:
        kwargs={"download":plan.download} if mode in ("distribution","mean","native_distribution_lifetime") else {}
        actual_mode="native_distribution" if mode=="native_distribution_lifetime" else mode
        out,s=execute(assets,hazard,sel,SCENARIOS,YEARS,actual_mode,chunk,**kwargs)
        stats=dict(s)
        if kwargs: stats.update(plan.stats())
    result=dict(n=len(assets),mode=mode,spatial=spatial,wall=time.perf_counter()-t,cpu=time.process_time()-cpu,
        rss_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,logical_requests=hazard.logical,
        distinct_semantic_requests=hazard.distinct,hazard_calls=hazard.calls,custom_calls=custom.details_calls,
        keys=len(out),**chunks(store),stats=stats)
    assert hazard.calls==1
    return out,result

def verify(n,chunk):
    resources,entries=data_fixture()
    points=assets_for(n,False)
    # Same semantic policy, only point requests: native must agree on entire
    # public result, including cross-source failure, path, units, details.
    native,nm=get_run(points,resources,entries,False,"native","details")
    general,gm=get_run(points,resources,entries,False,"union","details")
    c,e=compare(native,general,"details")
    assert c["valid"] and c["NO_DATA"]
    print("POINT_NATIVE_PARITY",json.dumps(dict(rows=c,max_mean_error=e,native=nm,general=gm)),flush=True)
    aa=assets_for(n,True)
    base,bm=get_run(aa,resources,entries,True,"union","details")
    tile,tm=get_run(aa,resources,entries,True,"tiled","details")
    c,e=compare(base,tile,"details")
    assert c["valid"] and c["NO_DATA"] and bm["chunk_gets"]==tm["chunk_gets"]
    assert bm["logical_requests"]>bm["distinct_semantic_requests"]
    print("MIXED_NATIVE_KERNEL_PARITY",json.dumps(dict(rows=c,max_mean_error=e,union=bm,tiled=tm)),flush=True)
    # Compare the two independent reducers to the pinned native model on a
    # simple known rectangle. Mixed native batch is not the oracle for #664.
    key=next(k for k in base if k.asset.id=="3" and k.hazard_type is Wind and k.scenario=="ssp245" and k.key_year==2050)
    good=base[key][0].hazard_data[0]
    assert isinstance(good,HazardEventDataResponse)
    x,y=TR.__invert__()*(key.asset.longitude,key.asset.latitude)
    # Geometry spans x-1.2..x+2.1 in original pixel grid; inclusive integer
    # nodes through floor(original+2.1), unlike point floor(original+.45).
    xi,yi=int(np.floor(x))+2,int(np.floor(y))+2
    expect=np.array([source_value(Wind,"max_speed",b,xi,yi,1,0) for b in range(4)])
    np.testing.assert_allclose(good.intensities,expect,rtol=0,atol=1e-10)
    # Native geometry loss: ensure material difference at actual kernel output.
    old,om=get_run(aa,resources,entries,True,"native","details")
    wrong=old[key][0].hazard_data[0]
    assert isinstance(wrong,HazardEventDataResponse)
    assert not np.array_equal(wrong.intensities,good.intensities)
    assert abs(old[key][0].impact.mean_impact()-base[key][0].impact.mean_impact())>1e-8
    print("UPSTREAM_KERNEL_SPATIAL_COUNTEREXAMPLE",json.dumps(dict(asset=key.asset.id,native=wrong.intensities.tolist(),correct=good.intensities.tolist(),native_mean=old[key][0].impact.mean_impact(),correct_mean=base[key][0].impact.mean_impact())),flush=True)
    for mode in ("native_distribution","native_distribution_lifetime","distribution","mean"):
        got,m=get_run(aa,resources,entries,True,"union",mode,chunk)
        c,e=compare(base,got,"mean" if mode=="mean" else "distribution")
        assert m["custom_calls"]==bm["custom_calls"]>0
        assert m["logical_requests"]==bm["logical_requests"] and m["chunk_gets"]==bm["chunk_gets"]
        if mode in ("distribution","mean"):
            assert m["stats"]["cdf"] and m["stats"]["deterministic"] and m["stats"]["fallback"] and m["stats"]["missing"]
            assert m["stats"]["max_pending"]<=chunk
        print("PROJECTED_CONSUMER_PASS",json.dumps(dict(rows=c,max_mean_error=e,run=m)),flush=True)
    print("PHASE5_INTEGRATED_PASS",flush=True)

def benchmark(n,chunk):
    # Equal output contract: projected distribution native vs compiled;
    # independent fresh workers, 3 repetitions per mode. No details vs
    # projected comparison represented as an optimization.
    modes=["native_distribution","native_distribution_lifetime","distribution","mean"]
    results={m:[] for m in modes}
    for trial in range(3):
        for mode in modes[trial:]+modes[:trial]:
            run=subprocess.run([sys.executable,__file__,"--worker","--mode",mode,"--n",str(n),"--chunk",str(chunk)],
                capture_output=True,text=True,check=True)
            line=next(l for l in run.stdout.splitlines() if l.startswith("PHASE5_WORKER "))
            r=json.loads(line.split(" ",1)[1]); results[mode].append(r); print(line,flush=True)
    for m,rs in results.items():
        med={k:statistics.median(r[k] for r in rs) for k in ("wall","cpu","rss_kib","chunk_gets","unique_chunks")}
        print("PHASE5_MEDIAN",json.dumps(dict(mode=m,n=n,**med)),flush=True)
    print("PHASE5_BENCH_PASS",flush=True)

if __name__=="__main__":
    logging.disable(logging.CRITICAL)
    p=argparse.ArgumentParser(); p.add_argument("--n",type=int,default=128); p.add_argument("--chunk",type=int,default=64)
    p.add_argument("--mode",default="distribution"); p.add_argument("--worker",action="store_true"); p.add_argument("--benchmark",action="store_true")
    a=p.parse_args()
    if a.worker:
        resources,entries=data_fixture()
        _,m=get_run(assets_for(a.n,True),resources,entries,True,"union",a.mode,a.chunk)
        print("PHASE5_WORKER "+json.dumps(m),flush=True)
    elif a.benchmark: benchmark(a.n,a.chunk)
    else: verify(a.n,a.chunk)
