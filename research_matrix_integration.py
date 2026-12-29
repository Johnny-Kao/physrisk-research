"""Research-only demand-aware batch execution prototype on exact #663."""
import argparse
from collections import defaultdict
from contextlib import ExitStack, contextmanager
from dataclasses import replace
import inspect
import json
from pathlib import Path
import statistics
import subprocess
import sys
import textwrap
import time
from unittest.mock import patch
import numpy as np

sys.path.insert(0,str(Path.cwd()))
from physrisk import requests
from physrisk.kernel import impact as im, risk as riskmod, impact_aggregator as ia
from physrisk.kernel.vulnerability_distrib import VulnerabilityDistrib, EmptyVulnerabilityDistrib
from physrisk.kernel.vulnerability_model import VulnerabilityModelAcuteBase
from physrisk.vulnerability_models import config_based_vuln_model_acute as cm
from physrisk.risk_models.portfolio_risk_model import CompanyRiskMeasureCalculator
from physrisk.kernel.hazards import RiverineInundation
from physrisk.kernel.impact_distrib import ImpactDistrib
from physrisk.api.v1.common import Asset as APIAsset, Assets
from physrisk.api.v1.impact_req_resp import AssetImpactRequest, AssetMeasuresSpecification, CalcSettings
from physrisk.data.scenario_year_resolution import resolve_exact_year
from physrisk.data.pregenerated_hazard_model import ZarrHazardModel
from physrisk.hazard_models.core_hazards import get_default_hazard_resource_selector
from physrisk.vulnerability_models.vulnerability import VulnerabilityModelSelectorFactory
from tests.vulnerability_models.test_config_based_vulnerability import create_store

BASE_IMPACTS=im.calculate_impacts
BASE_DIST=cm.ConfigBasedVulnerabilityModelAcute.get_distributions
BASE_COMPANY=CompanyRiskMeasureCalculator.calculate_risk_measures
BASE_DRILL=ia._asset_level_drilldown
COUNTS=defaultdict(int)

class LazyIdentity(VulnerabilityDistrib):
    """Keep full details available if a downstream caller actually accesses the matrix."""
    def __init__(self,hazard_type,intensity_bins,impact_bins,prob_matrix,hazard_indicator_id):
        self._hazard_type=hazard_type
        self._hazard_indicator_id=hazard_indicator_id
        self._intensity_bins=np.array(intensity_bins)
        self._impact_bins=np.array(impact_bins)
        self._prob_matrix=None
    @property
    def prob_matrix(self):
        if self._prob_matrix is None:
            COUNTS["identity_materialized"]+=1
            self._prob_matrix=np.eye(len(self._intensity_bins)-1)
        return self._prob_matrix

def compile_variant(fn,changes,extra):
    s=textwrap.dedent(inspect.getsource(fn))
    for a,b in changes:
        assert s.count(a)==1,(fn.__name__,a)
        s=s.replace(a,b)
    ns=dict(fn.__globals__)
    ns.update(extra)
    exec(compile(s,"<research-prototype:"+fn.__name__+">","exec"),ns)
    return ns[fn.__name__]

LAZY_DIST=compile_variant(BASE_DIST,[
    ("prob_matrix = np.eye(len(probabilities))","prob_matrix = None"),
    ("vul = VulnerabilityDistrib(","vul = (LazyIdentity if prob_matrix is None else VulnerabilityDistrib)("),
],{"LazyIdentity":LazyIdentity})

# Insert after each scenario's score computation, not before it. This is intentionally
# restricted to the response path: the direct model API must still return raw event arrays.
RELEASE_COMPANY=compile_variant(BASE_COMPANY,[
    ("    return measures, all_portfolio_quantities",
     "        for k, q in list(portfolio_quantities.items()):\n"
     "            if q.values is not None:\n"
     "                COUNTS['released_arrays'] += 1\n"
     "                portfolio_quantities[k] = replace(q, values=None)\n"
     "        COUNTS['scenario_finalized'] += 1\n"
     "    return measures, all_portfolio_quantities")
],{"replace":replace,"COUNTS":COUNTS})

def make_result(model,vul,event,p,hazard_data):
    return im.AssetImpactResult(
        impact=ImpactDistrib(vul.event_type,vul.impact_bins,p,
              hazard_indicator_id=vul.hazard_indicator_id,
              impact_type=model.impact_type,path=event.path),
        vulnerability=vul,event=event,hazard_data=hazard_data)

def failure(hazard_data):
    im.logger.exception("Research candidate retained per-asset failure")
    return im.AssetImpactResult(im.EmptyImpactDistrib(empty_reason=im.EmptyReason.EXCEPTION),
          hazard_data=hazard_data)

def batch_impacts(assets,hazard_model,vulnerability_model_selector,*,scenarios,years):
    # Preserve original selector order and consolidated I/O. Only batch the built-in
    # ConfigBased models, not arbitrary plugin callbacks or overridden get_impact_details.
    groups=defaultdict(list)
    for asset in assets:
        for model in vulnerability_model_selector.vuln_models_for(asset):
            groups[model].append(asset)
    result={}
    requests_by_case,responses=im._download_data_consolidated(hazard_model,groups,scenarios,years)
    for scenario in scenarios:
        for year in [-1] if scenario=="historical" else years:
            asset_requests=requests_by_case[im.ScenarioYear(scenario,year)]
            for model,model_assets in groups.items():
                eligible=(type(model) in (cm.ConfigBasedVulnerabilityModelAcute, cm.OEDHazusConfigBasedVulnerabilityModel)
                    and type(model).get_impact_details is VulnerabilityModelAcuteBase.get_impact_details)
                pending=defaultdict(list)
                def flush():
                    for items in pending.values():
                        matrices=np.stack([v.prob_matrix for _,_,v,_,_ in items])
                        probabilities=np.stack([e.prob for _,_,_,e,_ in items])
                        # Native per-asset products for incompatible/nonfinite inputs were
                        # already handled below. Each row keeps its original reduction axis.
                        products=(matrices.transpose(0,2,1) @ probabilities[...,None])[...,0]
                        COUNTS["batch_calls"]+=1
                        COUNTS["batched_assets"]+=len(items)
                        for (target,i,v,e,hd),p in zip(items,products):
                            try:
                                target[i]=make_result(model,v,e,p,hd)
                            except Exception:
                                target[i]=failure(hd)
                    pending.clear()
                for asset in model_assets:
                    hd=[responses[req] for req in im.get_iterable(asset_requests[(model,asset)])]
                    key=im.ImpactKey(asset,model.hazard_type,scenario,None if year==-1 else year)
                    target=result.setdefault(key,[])
                    try:
                        if any(isinstance(h,im.HazardDataFailedResponse) for h in hd):
                            target.append(im.AssetImpactResult(im.EmptyImpactDistrib(
                                empty_reason=im.EmptyReason.NO_DATA),hazard_data=hd))
                        elif eligible:
                            v,e=model.get_distributions(asset,hd)
                            if isinstance(v,EmptyVulnerabilityDistrib):
                                target.append(im.AssetImpactResult(im.EmptyImpactDistrib(),
                                     vulnerability=v,event=e,hazard_data=hd))
                            elif isinstance(v,LazyIdentity) and np.isfinite(e.prob).all():
                                COUNTS["identity_elided"]+=1
                                target.append(make_result(model,v,e,np.array(e.prob,copy=True),hd))
                            else:
                                m,p=v.prob_matrix,e.prob
                                if (m.ndim==2 and p.ndim==1 and m.shape[0]==len(p)
                                        and np.isfinite(m).all() and np.isfinite(p).all()):
                                    i=len(target)
                                    target.append(None)
                                    pending[(m.shape,m.dtype.str,p.dtype.str)].append((target,i,v,e,hd))
                                    if sum(map(len,pending.values())) >= 64:
                                        flush()
                                else:
                                    target.append(make_result(model,v,e,m.T @ p,hd))
                        elif isinstance(model,VulnerabilityModelAcuteBase):
                            value,v,e=model.get_impact_details(asset,hd)
                            target.append(im.AssetImpactResult(value,vulnerability=v,event=e,hazard_data=hd))
                        else:
                            target.append(im.AssetImpactResult(model.get_impact(asset,hd),hazard_data=hd))
                    except Exception:
                        target.append(failure(hd))
                flush()
    assert all(x is not None for vals in result.values() for x in vals)
    return result

@contextmanager
def execution_plan(req,mode):
    COUNTS.clear()
    with ExitStack() as stack:
        if mode=="planned":
            # Preserve full-detail requests and financial drilldowns. Only the exact
            # default company calculator is used by the controlled benchmark.
            if not (req.include_asset_level and req.include_calc_details):
                stack.enter_context(patch.object(cm.ConfigBasedVulnerabilityModelAcute,"get_distributions",LAZY_DIST))
                stack.enter_context(patch.object(riskmod,"calculate_impacts",batch_impacts))
            if req.measures_specification is None:
                def skip(*a,**kw):
                    COUNTS["drilldown_skipped"]+=1
                    return {}
                stack.enter_context(patch.object(ia,"_asset_level_drilldown",skip))
            stack.enter_context(patch.object(CompanyRiskMeasureCalculator,"calculate_risk_measures",RELEASE_COMPANY))
        yield

def build(case,n):
    lat=[22.30224,22.31150,22.45022,22.27034]
    lon=[114.18670,114.17774,114.02882,114.19268]
    hm=ZarrHazardModel(scenario_year_resolver=resolve_exact_year,
        resource_selector=get_default_hazard_resource_selector(),store=create_store(lat,lon))
    factory=VulnerabilityModelSelectorFactory(config=VulnerabilityModelSelectorFactory.embedded_vulnerability_config())
    selector=factory.vulnerability_model_selector(hazard_scope={RiverineInundation:None})
    calculator=CompanyRiskMeasureCalculator(n_events=4096,event_batch_sz=256)
    req=AssetImpactRequest(assets=Assets(items=[
        APIAsset(id=f"a{i:06}",occupancy_code=1050 if i%2==0 else 2000,
          latitude=lat[i%4],longitude=lon[i%4],aggregation_id=f"g{i%max(1,n//8):05}")
        for i in range(n)]),scenarios=["ssp585","historical"],years=[2050],
        include_asset_level=True,include_measures=True,include_calc_details=case=="details",
        use_case_id="company",calc_settings=CalcSettings(hazard_scope="RiverineInundation"),
        measures_specification=(AssetMeasuresSpecification(measure_ids=["mean"],
          quantity_types=["damage","disruption/revenue"]) if case=="drilldown" else None))
    def run(mode):
        with execution_plan(req,mode):
            res=requests._get_asset_impacts(req,hm,selector,portfolio_measure_calculator=calculator)
            # model_dump_json is the same public serialization boundary exercised by API clients.
            document=json.loads(res.model_dump_json())
            return document,dict(COUNTS)
    return run

def canonical(x):
    if isinstance(x,dict): return {k:canonical(v) for k,v in x.items()}
    if isinstance(x,list):
        v=[canonical(y) for y in x]
        # Allow ordering of keyed response records, but never reorder numeric event arrays.
        if v and all(isinstance(y,dict) and "key" in y for y in v):
            return sorted(v,key=lambda y:json.dumps(y["key"],sort_keys=True))
        return v
    return x

def compare(a,b,path=""):
    if isinstance(a,dict):
        assert a.keys()==b.keys(),path
        return max((compare(a[k],b[k],path+"/"+k) for k in a),default=0.)
    if isinstance(a,list):
        assert len(a)==len(b),path
        return max((compare(x,y,path+f"/{i}") for i,(x,y) in enumerate(zip(a,b))),default=0.)
    if isinstance(a,(float,int)) and not isinstance(a,bool):
        np.testing.assert_allclose(a,b,rtol=1e-12,atol=1e-13,err_msg=path)
        return float(abs(a-b)) if np.isfinite(a) and np.isfinite(b) else 0.
    assert a==b,(path,a,b)
    return 0.

def hwm():
    return next(int(l.split()[1]) for l in Path("/proc/self/status").read_text().splitlines() if l.startswith("VmHWM:"))

def main(args):
    if args.measure:
        run=build(args.case,args.assets)
        cpu=time.process_time(); start=time.perf_counter()
        result,counts=run(args.measure)
        result_data={"wall_s":time.perf_counter()-start,"cpu_s":time.process_time()-cpu,
                     "peak_rss_kib":hwm(),"counts":counts}
        print("MEASURE "+json.dumps(result_data),flush=True)
        return
    measures={"baseline":[],"planned":[]}
    for m in ("baseline","planned","planned","baseline","baseline","planned"):
        proc=subprocess.run([sys.executable,__file__,"--case",args.case,"--assets",str(args.assets),
              "--measure",m],capture_output=True,text=True)
        if proc.returncode:
            print(proc.stdout); print(proc.stderr,file=sys.stderr); proc.check_returncode()
        line=next(l for l in proc.stdout.splitlines() if l.startswith("MEASURE "))
        measures[m].append(json.loads(line[8:]))
    # Separate from fresh process measurements; compare the actual API responses.
    run=build(args.case,args.assets)
    x,_=run("baseline"); y,counts=run("planned")
    err=compare(canonical(x),canonical(y))
    assert counts.get("scenario_finalized",0)>0 and counts.get("released_arrays",0)>0,counts
    if args.case=="details":
        assert counts.get("identity_elided",0)==0 and counts.get("batched_assets",0)==0,counts
    else:
        assert counts.get("identity_elided",0)+counts.get("batched_assets",0)>0,counts
    if args.case=="drilldown":
        assert counts.get("drilldown_skipped",0)==0,counts
    else:
        assert counts.get("drilldown_skipped",0)>0,counts
    med={k:{metric:statistics.median(v[metric] for v in runs)
        for metric in ("wall_s","cpu_s","peak_rss_kib")} for k,runs in measures.items()}
    report={"case":args.case,"assets":args.assets,"max_abs_diff":err,"counts":counts,
        "median":med,"runs":measures,"wall_speedup":med["baseline"]["wall_s"]/med["planned"]["wall_s"],
        "cpu_speedup":med["baseline"]["cpu_s"]/med["planned"]["cpu_s"],
        "rss_change_pct":100*(med["planned"]["peak_rss_kib"]/med["baseline"]["peak_rss_kib"]-1)}
    print("RESULT "+json.dumps(report),flush=True)
    args.out.mkdir(exist_ok=True,parents=True)
    (args.out/(args.case+".json")).write_text(json.dumps(report,indent=2)+"\n")

if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("--case",choices=("summary","details","drilldown"),required=True)
    p.add_argument("--assets",type=int,default=256)
    p.add_argument("--measure",choices=("baseline","planned"))
    p.add_argument("--out",type=Path,default=Path("evidence"))
    main(p.parse_args())
