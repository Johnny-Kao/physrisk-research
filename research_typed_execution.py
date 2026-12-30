"""Research-only integrated kernel execution. Native selection, request consolidation,
and exact pinned acute pre-processing. No upstream edits; custom models native."""
import argparse, inspect, textwrap, time, resource, json, logging
from collections import defaultdict, Counter
from dataclasses import dataclass
import numpy as np
from physrisk.kernel.assets import Asset
from physrisk.kernel.hazards import Wind, RiverineInundation, ChronicHeat
from physrisk.kernel.hazard_model import HazardModel, HazardDataFailedResponse, HazardEventDataResponse, HazardParameterDataResponse
from physrisk.kernel.impact import calculate_impacts, _download_data_consolidated, ImpactKey
from physrisk.data.scenario_year_resolution import ScenarioYear
from physrisk.kernel.impact_distrib import ImpactDistrib, EmptyImpactDistrib, EmptyReason, ImpactType
from physrisk.kernel.vulnerability_model import CascadingVulnerabilityModelSelector, VulnerabilityModelAcuteBase
from physrisk.utils.helpers import get_iterable
from physrisk.vulnerability_models.config_based_vuln_model_acute import ConfigBasedVulnerabilityModelAcute, StandardOfProtection
from physrisk.vulnerability_models.config_based_vuln_model_param import ConfigBasedVulnerabilityModelParam
from physrisk.vulnerability_models.config_based_impact_curves import VulnerabilityConfigItem, PiecewiseLinearImpactCurve
from physrisk.vulnerability_models.config_cdf_based_vuln_function import CDFBasedVulnerabilityFunction
from physrisk.vulnerability_models.impact_function_selector import ConfigBasedImpactFunctionSelector

# Split native code at the exact materialization boundary. Failure to match fails CI.
native_method=ConfigBasedVulnerabilityModelAcute.get_distributions
src=textwrap.dedent(inspect.getsource(native_method))
marker="    if isinstance(curve, ImpactCurve):"
assert src.count(marker)==1
src=src.split(marker)[0].replace("def get_distributions(", "def prepare(")
assert src.count("return EmptyVulnerabilityDistrib(), EmptyHazardEventDistrib()")==1
src=src.replace("return EmptyVulnerabilityDistrib(), EmptyHazardEventDistrib()", "return None")
src+="    return curve, indicator_bin_edges, probabilities\n"
ns=dict(native_method.__globals__)
exec(compile(src,"<pinned-native-preprocessor>","exec"),ns)
prepare=ns["prepare"]

@dataclass
class Mean:
    hazard_type: type
    indicator: str
    impact_type: ImpactType
    path: tuple
    value: float

def mean_result(impact):
    if isinstance(impact, EmptyImpactDistrib): return impact
    return Mean(impact.hazard_type,impact.hazard_indicator_id,impact.impact_type,tuple(impact.path),impact.mean_impact())

def weights(curve, edges, p):
    grid=curve.haz_indicator
    w=np.zeros_like(edges); w[:,:-1]+=p*.5; w[:,1:]+=p*.5
    right=np.searchsorted(grid,edges,side="left")
    extra=right==len(grid); right[extra]-=1
    left=(right-1)%len(grid)
    frac=(edges-grid[left])/(grid[right]-grid[left]); frac[extra]=1.
    offset=np.arange(len(edges))[:,None]*len(grid)
    return (np.bincount((offset+left).ravel(),weights=(w*(1-frac)).ravel(),minlength=len(edges)*len(grid))+
            np.bincount((offset+right).ravel(),weights=(w*frac).ravel(),minlength=len(edges)*len(grid))).reshape(len(edges),len(grid))

def eligible(curve,e,p):
    return (e.dtype==np.float64 and p.dtype==np.float64 and len(p)>0 and
            np.isfinite(e).all() and np.isfinite(p).all() and
            (type(curve) is PiecewiseLinearImpactCurve or
             (type(curve) is CDFBasedVulnerabilityFunction and len(curve.haz_indicator)>1 and
              np.isfinite(curve.haz_indicator).all() and np.all(np.diff(curve.haz_indicator)>0) and
              np.isfinite(curve.cdf).all() and np.isfinite(curve.impact).all())))

def execute(assets, hazard, selector, scenarios, years, mode, chunk, *, download=_download_data_consolidated):
    if mode=="details":
        return calculate_impacts(assets,hazard,selector,scenarios=scenarios,years=years),Counter()
    native_only=mode.startswith("native_")
    mode=mode.removeprefix("native_")
    model_assets=defaultdict(list)
    for asset in assets:
        for model in selector.vuln_models_for(asset):
            model_assets[model].append(asset)
    requests,responses=download(hazard,model_assets,scenarios,years)
    results={}; pending=[]; stats=Counter()
    def put(slot,idx,model,data,bins,prob=None,value=None):
        path=tuple(d.path for d in data)
        if mode=="mean":
            slot[idx]=Mean(model.hazard_type,model.indicator_id,model.impact_type,path,float(value))
        else:
            slot[idx]=ImpactDistrib(model.hazard_type,bins,prob,hazard_indicator_id=model.indicator_id,impact_type=model.impact_type,path=list(path))
    def flush():
        if not pending: return
        stats["max_pending"]=max(stats["max_pending"],len(pending))
        groups=defaultdict(list)
        for row in pending: groups[(id(row[4]),len(row[6]))].append(row)
        for rows in groups.values():
            curve=rows[0][4]
            edges=np.stack([r[5] for r in rows]); p=np.stack([r[6] for r in rows])
            if type(curve) is CDFBasedVulnerabilityFunction:
                w=weights(curve,edges,p)
                op=np.diff(curve.cdf,axis=1)
                if mode=="mean":
                    value=w@(op@((curve.impact[:-1]+curve.impact[1:])*.5))
                else: q=w@op
                stats["cdf"]+=len(rows)
                stats["conditional_cells_avoided"]+=len(rows)*p.shape[1]*op.shape[1]
                for j,(slot,idx,model,data,*_) in enumerate(rows):
                    put(slot,idx,model,data,curve.impact,None if mode=="mean" else q[j],value[j] if mode=="mean" else None)
            else:
                # Native deterministic curve mapping, no identity matrix. Preserve per-row cap semantics.
                for j,(slot,idx,model,data,_,e,pp) in enumerate(rows):
                    bins=curve.get_impact(e.copy())
                    val=np.sum((bins[:-1]+bins[1:])*pp/2) if mode=="mean" else None
                    put(slot,idx,model,data,bins,pp,val)
                    stats["deterministic"]+=1
                    stats["conditional_cells_avoided"]+=len(pp)**2
        pending.clear()
    for scenario in scenarios:
        for year in [-1] if scenario=="historical" else years:
            req=requests[ScenarioYear(scenario,year)]
            for model,aa in model_assets.items():
                for asset in aa:
                    data=[responses[r] for r in get_iterable(req[model,asset])]
                    key=ImpactKey(asset,model.hazard_type,scenario,None if year==-1 else year)
                    slot=results.setdefault(key,[]); idx=len(slot); slot.append(None)
                    try:
                        if any(isinstance(d,HazardDataFailedResponse) for d in data):
                            slot[idx]=EmptyImpactDistrib(EmptyReason.NO_DATA); stats["missing"]+=1; continue
                        # Exact types only, no assumption of arbitrary selector/model purity.
                        if not native_only and type(model) is ConfigBasedVulnerabilityModelAcute and type(model.selector) is ConfigBasedImpactFunctionSelector:
                            prep=prepare(model,asset,data)
                            if prep is not None and eligible(*prep):
                                curve,e,p=prep
                                pending.append((slot,idx,model,data,curve,e,p))
                                if len(pending)>=chunk: flush()
                                continue
                        # Flush before executing arbitrary model code to preserve evaluation boundary.
                        flush()
                        v=(model.get_impact_details(asset,data)[0] if isinstance(model,VulnerabilityModelAcuteBase) else model.get_impact(asset,data))
                        slot[idx]=mean_result(v) if mode=="mean" else v
                        stats["fallback"]+=1
                    except Exception:
                        # Native kernel converts per-row errors to explicit absence.
                        slot[idx]=EmptyImpactDistrib(EmptyReason.EXCEPTION); stats["exception"]+=1
                flush()
    assert all(v is not None for vs in results.values() for v in vs)
    return results,stats

class SyntheticHazard(HazardModel):
    def __init__(self): self.calls=0; self.requests=0
    def get_hazard_data(self, requests):
        self.calls+=1; self.requests+=len(requests); out={}
        for r in requests:
            i=round(r.longitude*1000)
            path=f"test/{r.hazard_type.__name__}/{r.indicator_id}/{r.scenario}/{r.year}/{i}"
            if i%53==2 and r.scenario!="historical":
                out[r]=HazardDataFailedResponse(reason="synthetic missing"); continue
            if r.indicator_id=="flood_sop":
                out[r]=HazardParameterDataResponse(np.array([20. if i%2 else 0.]),path=path,units="years"); continue
            if r.hazard_type is ChronicHeat:
                out[r]=HazardParameterDataResponse(np.array([20.+i%10]),path=path,units="days/year"); continue
            if i%71==3 and r.scenario!="historical":
                out[r]=HazardParameterDataResponse(np.array([1.]),path=path); continue
            rp=np.array([2.,5.,10.,20.,50.,100.,500.])
            if i%3==0: rp=rp[:-2]
            x=np.linspace(0.1,1.,len(rp))*(1.+i%17/30+(0.1 if r.scenario=="ssp585" else 0)+(0.001*(r.year-2050) if r.year>0 else 0))
            if i%19==4: x[2]=x[1]*.8
            if r.hazard_type is Wind:
                x=x*70; unit="m/s"
                if i%11==0: x=x*3.6; unit="km/h"
            else: x=x*3; unit="m"
            out[r]=HazardEventDataResponse(rp,x,units=unit,path=path)
        return out

class Custom(ConfigBasedVulnerabilityModelAcute):
    def get_impact_details(self,asset,data):
        impact,v,e=super().get_impact_details(asset,data)
        if isinstance(impact,EmptyImpactDistrib): return impact,v,e
        return ImpactDistrib(impact.hazard_type,impact.impact_bin_edges,impact.probabilities*.75,
            impact.hazard_indicator_id,impact.impact_type,impact.path),v,e

def build(n):
    items=[]
    def add(hazard,indicator,typ,unit,x,y,kind=None,z=None,impact_id="damage"):
        items.append(VulnerabilityConfigItem(hazard_class=hazard,asset_class="Asset",asset_identifier="type="+typ,
            indicator_id=indicator,indicator_units=unit,points_x=x,points_y=y,points_kind=kind,points_z=z,impact_id=impact_id))
    for typ in ("a","b"):
        add("Wind","max_speed",typ,"m/s",[0.,30.,60.,100.],[0.,.2 if typ=="a" else .4,.75,1.],"beta",[0.,.1,.1,0.])
        add("RiverineInundation","flood_depth",typ,"m",[0.,1.,3.,5.],[0.,.1,.5,1.])
        add("ChronicHeat","days_test",typ,"days/year",[0.,100.],[0.,.4],impact_id="disruption")
        add("Wind","custom_speed",typ,"m/s",[0.,100.],[0.,.7],impact_id="disruption")
    sel=ConfigBasedImpactFunctionSelector(items)
    models=[ConfigBasedVulnerabilityModelAcute(hazard_class=Wind,indicator_id="max_speed",impact_type=ImpactType.damage,selector=sel),
            ConfigBasedVulnerabilityModelAcute(hazard_class=RiverineInundation,indicator_id="flood_depth",impact_type=ImpactType.damage,selector=sel),
            ConfigBasedVulnerabilityModelParam(hazard_class=ChronicHeat,indicator_id="days_test",impact_type=ImpactType.disruption,selector=sel),
            Custom(hazard_class=Wind,indicator_id="custom_speed",impact_type=ImpactType.disruption,selector=sel)]
    return [Asset(latitude=1.,longitude=i/1000,id=str(i),type="a" if i%2==0 else "b") for i in range(n)],CascadingVulnerabilityModelSelector(CascadingVulnerabilityModelSelector.index_models(models))

def run(n, mode, chunk):
    assets,sel=build(n); hazard=SyntheticHazard()
    t=time.perf_counter(); cpu=time.process_time()
    output,stats=execute(assets,hazard,sel,["historical","ssp245","ssp585"],[2030,2050],mode,chunk)
    elapsed=time.perf_counter()-t; elapsed_cpu=time.process_time()-cpu
    report=dict(mode=mode,n=n,wall=elapsed,cpu=elapsed_cpu,rss_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,requests=hazard.requests,calls=hazard.calls,keys=len(output),stats=dict(stats))
    return output,report

def verify(n,chunk):
    assets,sel=build(n)
    def go(mode):
        h=SyntheticHazard()
        return execute(assets,h,sel,["historical","ssp245","ssp585"],[2030,2050],mode,chunk)
    ref,_=go("details"); dist,stats=go("distribution"); means,mstats=go("mean")
    assert list(ref)==list(dist)==list(means)
    count=Counter(); err=0.
    for k in ref:
        assert len(ref[k])==len(dist[k])==len(means[k])
        for row,d,m in zip(ref[k],dist[k],means[k]):
            want=row.impact
            if isinstance(want,EmptyImpactDistrib):
                assert isinstance(d,EmptyImpactDistrib) and isinstance(m,EmptyImpactDistrib)
                assert want.empty_reason==d.empty_reason==m.empty_reason
                count[want.empty_reason.name]+=1; continue
            assert (want.hazard_type,want.hazard_indicator_id,want.impact_type,tuple(want.path))==(m.hazard_type,m.indicator,m.impact_type,m.path)
            assert (want.hazard_type,want.hazard_indicator_id,want.impact_type,tuple(want.path))==(d.hazard_type,d.hazard_indicator_id,d.impact_type,tuple(d.path))
            np.testing.assert_array_equal(d.impact_bin_edges,want.impact_bin_edges)
            np.testing.assert_allclose(d.probabilities,want.probabilities,rtol=1e-11,atol=2e-14)
            np.testing.assert_allclose(m.value,want.mean_impact(),rtol=1e-11,atol=2e-14)
            err=max(err,abs(m.value-want.mean_impact()))
            count["valid"]+=1
    assert stats["cdf"] and stats["deterministic"] and stats["fallback"] and stats["missing"] and stats["exception"],stats
    assert count["NO_DATA"] and count["EXCEPTION"] and stats["max_pending"]<=chunk
    print("INTEGRATION "+json.dumps(dict(rows=dict(count),max_mean_error=err,distribution=dict(stats),mean=dict(mstats))),flush=True)

if __name__=="__main__":
    logging.disable(logging.CRITICAL)
    p=argparse.ArgumentParser(); p.add_argument("--mode",choices=["verify","details","native_distribution","distribution","native_mean","mean"],default="verify"); p.add_argument("--n",type=int,default=128);p.add_argument("--chunk",type=int,default=64)
    a=p.parse_args()
    if a.mode=="verify": verify(a.n,a.chunk)
    else:
        _,r=run(a.n,a.mode,a.chunk); print("MEASURE "+json.dumps(r),flush=True)
