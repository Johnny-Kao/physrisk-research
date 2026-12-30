"""Phase 3: independently resolve actual request incidence, then share physical reads.

Research-only candidate. A_sparse and B_sparse use identical request-local
ownership/dependencies; A retains shape-list reader, B uses independent reducers.
The current batch-wide ownership remains available through phase 2 unchanged.
"""
import asyncio
from collections import defaultdict
from dataclasses import dataclass
import hashlib
import json
import random
import resource as unix_resource
import statistics
import subprocess
import sys
import time

import numpy as np
import shapely
from shapely.geometry import Point
from physrisk.data.hazard_data_provider import CascadingHazardDataProvider, DataSourcingError
from physrisk.data.pregenerated_hazard_model import ZarrHazardModel
from physrisk.data.scenario_year_resolution import ScenarioYear, resolve_exact_year, InterpolatedYearResolver
from physrisk.data.zarr_reader import ZarrReader
from physrisk.kernel.hazard_model import HazardDataFailedResponse, HazardEventDataResponse, HazardParameterDataResponse
from physrisk.kernel.hazards import RiverineInundation, IndicatorData, indicator_data

from research_spatial_sampling import Spec, xy, rect, plan_source, chunks
from research_spatial_provider import ResearchModel, Selector, store_for, resource, req, signature, event, verify

@dataclass(frozen=True)
class Claim:
    index: int
    pair: ScenarioYear
    resource_path: str
    resource_units: str
    inputs: tuple  # (concrete source path, weight), native temporal order

@dataclass
class Sample:
    values: np.ndarray
    indices: np.ndarray
    units: str
    path: str

class SparseProvider(CascadingHazardDataProvider):
    def __init__(self,*args,mode="B",**kwargs):
        super().__init__(*args,**kwargs)
        self.mode=mode
        self.trace={}
        self.claims={}

    def _missing_dataset(self,indicator_id,error):
        return DataSourcingError(f"Dataset not found for hazard type {self.hazard_type.__name__} "
                                f"indicator ID {indicator_id}: {error.args[0]}")

    async def resolve(self,specs,demand,indicator_id,hint):
        """Resolve first eligible resource for each actual (sample,pair).
        Coverage is checked on the first weighted input, as for native singleton.
        A single bounds query may cover several requests/pairs sharing that path.
        No sampling reads are performed here.
        """
        remaining=set(demand)
        claims={}
        bounds_queries=0
        for res in self._resource_selector.get_resources(self.hazard_type,indicator_id=indicator_id,hint=hint):
            if not remaining:
                break
            by_pair=defaultdict(set)
            for i,pair in remaining:
                by_pair[pair].add(i)
            candidates={}
            coverage_by_path=defaultdict(set)
            for pair,ids in by_pair.items():
                weighted=self._scenario_year_resolver(res.scenarios,pair)
                if weighted is None:
                    continue
                if len(weighted.weights) not in (1,2):
                    raise ValueError("Expected one or two weighted inputs")
                inputs=tuple((res.path_for_scenario_year(s.scenario,s.year),w) for s,w in weighted.weights)
                candidates[pair]=inputs
                coverage_by_path[inputs[0][0]].update(ids)
            covered={}
            for path,ids in sorted(coverage_by_path.items()):
                ids=sorted(ids)
                try:
                    mask=await self._reader.in_bounds_async(path,
                        np.array([specs[i].point.x for i in ids]),
                        np.array([specs[i].point.y for i in ids]),self._interpolation)
                except KeyError as e:
                    raise self._missing_dataset(indicator_id,e) from e
                covered[path]={i for i,ok in zip(ids,mask) if ok}
                bounds_queries+=1
            for pair,inputs in candidates.items():
                for i in by_pair[pair]&covered[inputs[0][0]]:
                    claims[i,pair]=Claim(i,pair,res.path,res.units,inputs)
                    remaining.remove((i,pair))
        self.trace["bounds_queries"]=bounds_queries
        self.claims=claims
        return claims

    async def execute(self,specs,claims,indicator_id):
        """Only physical dependencies of claimed requests are read.
        Shared source paths and sampling specs are read once per batch.
        """
        by_path=defaultdict(set)
        for (i,_),claim in claims.items():
            for path,_ in claim.inputs:
                by_path[path].add(i)
        async def read(path,ids):
            ids=sorted(ids)
            group=[specs[i] for i in ids]
            if self.mode=="A":
                vals,indices,units=await self._reader.get_max_curves_async(path,
                    [s.shape() for s in group],self._interpolation)
                # Scope: A comparator valid for interior floor samples, not a
                # corrected general geometry implementation.
                return path,{i:vals[j] for j,i in enumerate(ids)},np.asarray(indices),units,None,None
            vals,n,u,indices,units,bounds=await self._reader._async(
                getattr(self,"sampling_executor",plan_source)(self._reader,path,group,with_metadata=True))
            if not np.all(bounds):
                raise ValueError("inconsistent geographic coverage across scenario/year sources")
            return path,{i:vals[specs[i].name] for i in ids},indices,units,n,u
        try:
            data=await asyncio.gather(*(read(path,ids) for path,ids in sorted(by_path.items())))
        except KeyError as e:
            raise self._missing_dataset(indicator_id,e) from e
        self.trace.update({"concrete_reads":len(data),
                           "spatial_dependencies":sum(map(len,by_path.values())),
                           "scalar_dependencies":sum(x[4] or 0 for x in data) if self.mode=="B" else None,
                           "unique_scalar_dependencies":sum(x[5] or 0 for x in data) if self.mode=="B" else None})
        source={path:(values,indices,units) for path,values,indices,units,_,_ in data}
        result={}
        for key,claim in claims.items():
            i=claim.index
            path,w0=claim.inputs[0]
            values,indices,units=source[path]
            units=claim.resource_units if units=="default" else units
            v0=values[i]
            v=v0*w0
            if len(claim.inputs)==2:
                path1,w1=claim.inputs[1]
                values1,_,units1=source[path1]
                units1=claim.resource_units if units1=="default" else units1
                if units!=units1:
                    raise ValueError(f"inconsistent units across interpolation inputs for {claim.pair}")
                v1=values1[i]
                v=v+v1*w1
                # Same native extrapolation guard, but scoped to a single
                # logical request (not all the unrelated rows in a batch).
                if len(v0)>1 and ((w0>0>w1) or (w1>0>w0)):
                    if np.all(np.diff(v0)>=0) and np.all(np.diff(v1)>=0):
                        v[1:]-=np.minimum(np.diff(v),0.)
                    elif np.all(np.diff(v0)<=0) and np.all(np.diff(v1)<=0):
                        v[1:]-=np.maximum(np.diff(v),0.)
            result[key]=Sample(v,indices,units,claim.resource_path)
        return result

    async def get_sparse_data(self,specs,demand,indicator_id,hint):
        self.trace={"requests":len(demand)}
        claims=await self.resolve(specs,demand,indicator_id,hint)
        self.trace["claimed"]=len(claims)
        return await self.execute(specs,claims,indicator_id)

class SparseModel(ZarrHazardModel):
    def __init__(self,*,resource_selector,scenario_year_resolver,store,mode="B",**kwargs):
        reader=ZarrReader(store=store)
        super().__init__(resource_selector=resource_selector,scenario_year_resolver=scenario_year_resolver,
                         reader=reader,**kwargs)
        self.hazard_data_providers={
            h:SparseProvider(h,resource_selector,scenario_year_resolver,zarr_reader=reader,
                           interpolation=kwargs.get("interpolation","floor"),mode=mode)
            for h in resource_selector.hazard_indicators()
        }

    async def _get_batch_data(self,hazard_type,indicator_id,hint,batch):
        # Retain native model-level grouping and response conversion, but
        # transport actual (spec,pair) incidence rather than Cartesian product.
        provider=self.hazard_data_providers.get(hazard_type)
        if provider is None:
            err=Exception(f"no hazard data provider for hazard type {hazard_type.__name__}")
            return {r:HazardDataFailedResponse(err=err) for r in batch}
        lookup={}
        specs=[]
        keys=[]
        for r in batch:
            sampling_key=(r.latitude,r.longitude,r.buffer,r.geometry.wkb if r.geometry is not None else None)
            i=lookup.get(sampling_key)
            if i is None:
                i=len(specs)
                lookup[sampling_key]=i
                specs.append(Spec(str(i),Point(r.longitude,r.latitude),geometry=r.geometry,buffer=r.buffer,
                                  interpolation=provider._interpolation))
            if r.buffer is not None and not 0<=r.buffer<=1000:
                raise ValueError("The buffer must be an integer between 0 and 1000 metres.")
            keys.append((i,ScenarioYear(r.scenario,-1 if r.scenario=="historical" else r.year)))
        results=await provider.get_sparse_data(specs,set(keys),indicator_id,hint)
        responses={}
        is_event=indicator_data(hazard_type,indicator_id)==IndicatorData.EVENT
        nan_is_zero=(hazard_type,indicator_id) in self._nan_is_zero
        nan_is_no_data=(hazard_type,indicator_id) in self._nan_is_no_data
        for r,key in zip(batch,keys):
            result=results.get(key)
            if result is None:
                # Singleton native request has no result key in this case,
                # unlike a batch with another successfully covered coordinate.
                responses[r]=HazardDataFailedResponse(reason="no data available")
                continue
            values=result.values.copy()
            indices=result.indices
            if is_event:
                valid=~np.isnan(values)
                periods,intensities=indices[valid],values[valid]
                if len(periods)==0:
                    periods,intensities=np.array([100]),np.array([0])
                responses[r]=HazardEventDataResponse(periods,intensities.astype("float64"),result.units,result.path)
            else:
                if nan_is_no_data and np.any(np.isnan(values)):
                    responses[r]=HazardDataFailedResponse(reason="unexpected nan")
                    continue
                if nan_is_zero:
                    values[np.isnan(values)]=0.
                    values[values<0.]=0.
                responses[r]=HazardParameterDataResponse(values.astype("float64"),indices,result.units,result.path)
        return responses

def run(mode,resources,entries,requests,resolver=resolve_exact_year,*,measure=False):
    store=store_for(entries)
    kw=dict(resource_selector=Selector(resources),scenario_year_resolver=resolver,store=store)
    if mode=="native":
        model=ZarrHazardModel(**kw)
    elif mode in ("A_sparse","B_sparse"):
        model=SparseModel(**kw,mode=mode[0])
    else:
        model=ResearchModel(**kw,mode="B")
    provider=model.hazard_data_providers[RiverineInundation]
    t0=time.perf_counter()
    c0=time.process_time()
    rss0=unix_resource.getrusage(unix_resource.RUSAGE_SELF).ru_maxrss
    if mode in ("singleton","native_singleton","pair_local"):
        groups=defaultdict(list)
        for i,r in enumerate(requests):
            groups[(r.scenario,r.year) if mode=="pair_local" else i].append(r)
        responses={}
        for group in groups.values():
            responses.update(model.get_hazard_data(group))
    else:
        responses=model.get_hazard_data(requests)
    wall=time.perf_counter()-t0
    cpu=time.process_time()-c0
    rss=unix_resource.getrusage(unix_resource.RUSAGE_SELF).ru_maxrss
    signatures=[signature(responses[r]) for r in requests]
    trace=getattr(provider,"trace",{})
    metrics=dict(chunks(store),wall_s=wall,cpu_s=cpu,peak_rss_kib=rss,pre_rss_kib=rss0)
    if isinstance(trace,dict):
        metrics.update(trace)
    elif trace:
        metrics.update(concrete_reads=len(trace),spatial_dependencies=sum(t[1] for t in trace),
                       scalar_dependencies=sum(t[2] for t in trace),
                       unique_scalar_dependencies=sum(t[3] for t in trace))
    return signatures,metrics,getattr(provider,"claims",{})

def oracle_cases():
    # Mixed sparse scenario requests, including no eligible path. The
    # singleton phase-2 B model is the independent logical-ownership oracle.
    resources=[resource("regional",{"ssp245":[2030]}),
               resource("wide",{"ssp245":[2030],"ssp585":[2030]})]
    entries=[("regional/ssp245_2030",0,10,"m"),
             ("wide/ssp245_2030",32,100,"m"),("wide/ssp585_2030",32,200,"m")]
    p=[xy(x,10.5) for x in [10.5,40.5,80.5,100.5]]
    requests=[req(x,s) for x in p for s in ["ssp245","ssp585"]]
    requests += [req(p[1],"ssp585",geometry=rect(38.25,9.25,42.75,11.75)),
                 req(p[1],"ssp245",buffer=500),req(p[1],"ssp585",buffer=0)]
    nd=("failed","no data available")
    want=[event((10.,10.),"regional"),nd,event((10.,10.),"regional"),event((200.,200.),"wide"),
          event((100.,100.),"wide"),event((200.,200.),"wide"),nd,nd,
          event((200.,200.),"wide"),event((10.,10.),"regional"),event((200.,200.),"wide")]
    singleton,_,_=run("singleton",resources,entries,requests)
    verify("SINGLETON_ORACLE",singleton,want)
    legacy,_,_=run("legacy",resources,entries,requests)
    assert legacy!=want
    print("LEGACY_DIFFERENT_RESULTS",sum(a!=b for a,b in zip(legacy,want)))
    for mode in ["A_sparse","B_sparse"]:
        result,metrics,claims=run(mode,resources,entries,requests)
        verify("REQUEST_LOCAL_"+mode,result,want)
        assert len(claims)==8
        assert {c.resource_path for c in claims.values()}=={"regional/{scenario}_{year}","wide/{scenario}_{year}"}
        print("CLAIMS_"+mode,json.dumps(sorted((c.index,c.pair.scenario,c.pair.year,c.resource_path,list(c.inputs)) for c in claims.values())))
        print("METRICS_"+mode,json.dumps(metrics))
        verify("PERMUTED_"+mode,run(mode,resources,entries,requests[::-1])[0][::-1],want)
        # A sparse sub-batch must not change any request's output.
        selected=[3,8,9]
        verify("SUBBATCH_"+mode,run(mode,resources,entries,[requests[i] for i in selected])[0],
               [want[i] for i in selected])
    # An actual point-only singleton native oracle also agrees with candidate.
    verify("NATIVE_SINGLETON_CONTROL",run("B_sparse",resources,entries,requests[:8])[0],
           [run("native",resources,entries,[r])[0][0] for r in requests[:8]])
    # A claimed but missing measurement remains native acute zero; no fallback.
    missing=[("regional/ssp245_2030",0,-9999,"m")]+entries[1:]
    verify("MISSING_NOT_FALLBACK",run("B_sparse",resources,missing,[requests[0],requests[2]])[0],
           [event((0.,),"regional",(100,))]*2)
    # Interpolation with shared source dependencies, provenance and exact weights.
    res=[resource("moving",{"ssp585":[2030,2050]})]
    e=np.zeros((2,64,64),dtype=np.float32)
    l=e.copy()
    e[:,10,10]=[10,20]
    l[:,10,12]=[10,20]
    ent=[("moving/ssp585_2030",0,e,"m"),("moving/ssp585_2050",0,l,"m")]
    r=[req(xy(10.5,10.5),year=y,geometry=rect(9.25,9.25,12.75,11.75)) for y in [2030,2040,2050,2060]]
    r+=[req(xy(10.5,10.5),year=2040)]
    answer,met,cl=run("B_sparse",res,ent,r,InterpolatedYearResolver())
    verify("SHARED_YEAR_SOURCES",answer,run("singleton",res,ent,r,InterpolatedYearResolver())[0])
    assert met["concrete_reads"]==2 and len(cl)==5
    middle=next(c for c in cl.values() if c.index==0 and c.pair.year==2040)
    assert middle.inputs==(("moving/ssp585_2030",0.5),("moving/ssp585_2050",0.5))
    print("SHARED_YEAR_METRICS",json.dumps(met))

def monotonic_case():
    # New independent batch-sensitive scientific contract:
    # increasing return-period curve at A; decreasing curve at B. Native
    # extrapolation guard tests all rows together, so A is not corrected in batch.
    a=np.zeros((2,64,64),dtype=np.float32)
    b=a.copy()
    a[:,10,10]=[1,11]
    b[:,10,10]=[4,5]
    a[:,10,12]=[5,2]
    b[:,10,12]=[7,1]
    resources=[resource("time",{"ssp585":[2030,2050]})]
    entries=[("time/ssp585_2030",0,a,"m"),("time/ssp585_2050",0,b,"m")]
    requests=[req(xy(10.5,10.5),year=2060),req(xy(12.5,10.5),year=2060)]
    resolver=InterpolatedYearResolver()
    singleton=[run("native",resources,entries,[r],resolver)[0][0] for r in requests]
    want=[event((5.5,5.5),"time"),event((8.,0.5),"time")]
    verify("EXTRAPOLATION_SINGLETON",singleton,want)
    native=run("native",resources,entries,requests,resolver)[0]
    verify("EXTRAPOLATION_NATIVE_BATCH",native,[event((5.5,2.),"time"),want[1]])
    verify("EXTRAPOLATION_B_SPARSE",run("B_sparse",resources,entries,requests,resolver)[0],want)

def errors():
    p=xy(40.5,10.5)
    r=[resource("time",{"ssp585":[2030,2050]})]
    cases=[("missing",[("time/ssp585_2030",0,10,"m")],DataSourcingError,"Dataset not found"),
           ("units",[("time/ssp585_2030",0,10,"m"),("time/ssp585_2050",0,20,"cm")],
            ValueError,"inconsistent units"),
           ("coverage",[("time/ssp585_2030",0,10,"m"),("time/ssp585_2050",64,20,"m")],
            ValueError,"inconsistent geographic coverage")]
    for label,entries,exc,message in cases:
        for mode in ["native","B_sparse"]:
            try:
                run(mode,r,entries,[req(p,year=2040)],InterpolatedYearResolver())
            except exc as e:
                assert message in str(e),(label,str(e))
                print("ERROR_CONTRACT",label,mode,str(e))
            else:
                raise AssertionError((label,mode))

def bench_fixture(workload):
    resources=[resource("full",{"ssp245":[2030,2050],"ssp585":[2030,2050]})]
    y,x=np.indices((64,64))
    entries=[]
    for j,s in enumerate(["ssp245","ssp585"]):
        for k,year in enumerate([2030,2050]):
            v=(100*j+10*k+y/64+x/128).astype(np.float32)
            entries.append((f"full/{s}_{year}",0,np.stack([v,v+1]),"m"))
    requests=[]
    for i,y in enumerate(range(0,64,8)):
        for j,x in enumerate(range(0,64,8)):
            p=xy(x+2.5,y+2.5)
            if workload=="sparse_mixed":
                # each location only requests one scenario; both intermediate
                # years reuse the same two concrete data arrays.
                scenarios=["ssp245" if (i+j)%2==0 else "ssp585"]
                years=[2030,2035,2045,2050]
                geometries=[None,rect(x+1.25,y+1.25,x+3.75,y+3.75)]
            else:
                scenarios=["ssp245","ssp585"]
                years=[2030,2040,2050]
                geometries=[None]
            for s in scenarios:
                for y0 in years:
                    for g in geometries:
                        requests.append(req(p,s,year=y0,geometry=g))
    return resources,entries,requests

def bench_one(workload,mode):
    resources,entries,requests=bench_fixture(workload)
    val,metrics,_=run(mode,resources,entries,requests,InterpolatedYearResolver())
    assert all(x[0]=="event" for x in val)
    # Stable scientific result fingerprint, rounded solely for float32/64
    # compute-order noise. Oracle checks exact-ish values below independently.
    rounded=[(x[0],[round(v,5) for v in x[1]],x[2],x[3],x[4]) for x in val]
    digest=hashlib.sha256(json.dumps(rounded).encode()).hexdigest()
    print(json.dumps({"workload":workload,"mode":mode,"n":len(requests),"digest":digest,**metrics}))

def benchmark():
    # Isolated fresh process per measurement, deterministic interleaved order.
    # MemoryStore, CPU/RSS include Python planning/reading/reduction, not dataset
    # creation; process highwater includes initialization/imports.
    rows=[]
    for workload in ["sparse_mixed","dense_points"]:
        modes=["pair_local","A_sparse","B_sparse"]
        for rep in range(3):
            order=modes.copy()
            random.Random(101+rep).shuffle(order)
            for mode in order:
                cp=subprocess.run([sys.executable,__file__,"--bench-one",workload,mode],
                                  check=True,text=True,capture_output=True)
                row=json.loads(cp.stdout.strip().splitlines()[-1])
                rows.append(row)
                print("BENCH_RAW",json.dumps(row))
        group=[r for r in rows if r["workload"]==workload]
        assert len({r["digest"] for r in group})==1,[(r["mode"],r["digest"]) for r in group]
        for mode in modes:
            v=[r for r in group if r["mode"]==mode]
            summary={k:statistics.median(r[k] for r in v)
                     for k in ["chunk_gets","unique_chunks","wall_s","cpu_s","peak_rss_kib","pre_rss_kib","concrete_reads","spatial_dependencies"]}
            print("BENCH_MEDIAN",json.dumps({"workload":workload,"mode":mode,"n":v[0]["n"],**summary}))
        assert next(r["chunk_gets"] for r in group if r["mode"]=="B_sparse")<next(
            r["chunk_gets"] for r in group if r["mode"]=="pair_local")
        assert next(r["chunk_gets"] for r in group if r["mode"]=="B_sparse")==next(
            r["chunk_gets"] for r in group if r["mode"]=="A_sparse")
    print("PHASE3_BENCH_PASS")

if __name__=="__main__":
    if len(sys.argv)>1 and sys.argv[1]=="--bench-one":
        bench_one(sys.argv[2],sys.argv[3])
    elif len(sys.argv)>1 and sys.argv[1]=="--benchmark":
        benchmark()
    else:
        oracle_cases()
        monotonic_case()
        errors()
        print("PHASE3_SPARSE_OWNERSHIP_PASS")
