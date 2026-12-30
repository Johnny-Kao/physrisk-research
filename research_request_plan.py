"""Phase 5: request-dependent financial evaluation and raw-result lifetime."""
import argparse
from collections import defaultdict
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
import functools
import json
from pathlib import Path
import statistics
import subprocess
import sys
import time
from unittest.mock import patch
import numpy as np
import research_matrix_integration as base
from physrisk.kernel import impact_aggregator as ia
from physrisk.kernel.risk import RiskQuantityKey as K, QuantityType as QT
from physrisk.kernel.financial_model import DefaultFinancialModel
from physrisk.risk_models.portfolio_risk_model import CompanyRiskMeasureCalculator, FinancialDataStore
from physrisk.api.v1.common import FinancialDetails
from physrisk.kernel.insurance_model import SectoralInsuranceData
from physrisk.vulnerability_models.config_based_impact_curves import DowntimeConfigItem

COUNTS=defaultdict(int)
STAGES=defaultdict(float)
LIVE=[]
BASE_COMPANY=CompanyRiskMeasureCalculator.calculate_risk_measures
NATIVE_DRILL=ia._asset_level_drilldown
P=ia._DRILLDOWN_EXCEEDANCE_PROBS

@dataclass(frozen=True)
class OutputPlan:
    enabled: bool
    drill: str
    mean: bool=False
    rp: bool=False
    semi: bool=False

def make_plan(req,calc):
    # Exact supported consumer, not public calculator protocol or arbitrary callbacks.
    if (type(calc) is not CompanyRiskMeasureCalculator or not req.include_measures
        or calc._insurance_provider is not None or calc._downtime_config):
        return OutputPlan(False,"native")
    spec=req.measures_specification
    if spec is None:
        return OutputPlan(True,"none")
    mids=set(spec.measure_ids)&base.requests._ALL_FINANCIAL_MEASURE_IDS
    q=set(spec.quantity_types)&{"damage","disruption/revenue","disruption/costs"}
    if not mids or not q:
        return OutputPlan(True,"none")
    # Revenue depends on both mean and RP for existence. Preserve native here.
    if q=={"damage"}:
        return OutputPlan(True,"damage","mean" in mids,
                          bool(mids&set(base.requests._RP_MEASURE_IDS)),
                          "semi_std_dev" in mids)
    return OutputPlan(True,"native")

class PartialDamage:
    """Research-only view: an undeclared output read raises instead of returning a fake zero."""
    values=None
    def __init__(self,fields): self.fields=fields
    def __getattr__(self,name):
        if name in self.fields: return self.fields[name]
        raise AssertionError("Unplanned financial output read: "+name)

def damage_drill(plan,inputs,financial_model,asset_tiv,asset_revenue):
    if (type(financial_model) is not DefaultFinancialModel
        or type(financial_model.data_provider) is not FinancialDataStore
        or financial_model.downtime_config.models):
        COUNTS["drill_fallback"]+=1
        return NATIVE_DRILL(inputs,financial_model,asset_tiv,asset_revenue)
    results={}
    accum={}
    for h,curves_list in inputs.impacts_exceed_curves_sorted.items():
        indices=inputs.idx_in_all_acute_impacted_assets[h]
        for i,curves in enumerate(curves_list):
            if curves.damage is None: continue
            asset=inputs.all_acute_impacted_assets[indices[i]]
            distrib,ec=curves.damage
            tiv=asset_tiv[asset]
            fields={}
            sums=accum.setdefault(asset,{})
            if plan.mean:
                value=tiv*distrib.mean_impact()
                value=value/tiv if tiv>0. else value
                fields["mean"]=value
                sums["mean"]=sums.get("mean",0.)+value
                COUNTS["damage_mean"]+=1
            if plan.rp:
                frac=np.maximum.accumulate(ec.get_value(P))
                values=tiv*frac
                values=values/tiv if tiv>0. else values
                curve=ia.ExceedanceCurve(P,values)
                fields["exceedance_curve"]=curve
                if "exceedance_curve" not in sums: sums["exceedance_curve"]=np.zeros(len(P))
                sums["exceedance_curve"]+=curve.get_value(P)
                COUNTS["damage_rp"]+=1
            if plan.semi:
                semi=distrib.semi_standard_deviation()
                fields["semi_standard_deviation"]=semi
                sums["semi_standard_deviation"]=sums.get("semi_standard_deviation",0.)+semi**2
                COUNTS["damage_semi"]+=1
            results[K(QT.DAMAGE,asset,None,h)]=PartialDamage(fields)
            COUNTS["damage_records"]+=1
    for asset,fields in accum.items():
        if plan.rp: fields["exceedance_curve"]=ia.ExceedanceCurve(P,fields["exceedance_curve"])
        if plan.semi: fields["semi_standard_deviation"]=float(np.sqrt(fields["semi_standard_deviation"]))
        results[K(QT.DAMAGE,asset,None,None)]=PartialDamage(fields)
    COUNTS["selective_drill"]+=1
    return results

def observe(quantities,stage):
    # Only logical raw arrays referenced by the result dictionaries; RSS is separate.
    sizes=[q.values.nbytes for scenario in quantities.values() for q in scenario.values()
           if q.values is not None]
    LIVE.append(dict(stage=stage,bytes=sum(sizes),arrays=len(sizes)))

def release_group(quantities,aggregation_id,mitigated):
    for qt in (QT.DAMAGE,QT.REVENUE_LOSS,QT.COSTS_INCREASE):
        key=K(quantity=qt,aggregation_id=aggregation_id,mitigated=mitigated)
        q=quantities[key]
        if q.values is not None:
            COUNTS["released_bytes"]+=q.values.nbytes
            COUNTS["released_arrays"]+=1
            quantities[key]=replace(q,values=None)

def company_variant(release):
    changes=[
      ("all_portfolio_quantities[(scenario, year)] = portfolio_quantities",
       "all_portfolio_quantities[(scenario, year)] = portfolio_quantities\n        observe(all_portfolio_quantities,'before_scores')"),
      ("    return measures, all_portfolio_quantities",
       "        observe(all_portfolio_quantities,'after_scores')\n    return measures, all_portfolio_quantities")]
    if release:
        changes.append(("            measures[\n","            release_group(portfolio_quantities,aggregation_id,mitigated)\n            del damage,revenue_loss,costs_increase\n            measures[\n"))
    # Source replacement indentation is sensitive: match complete original line,
    # not a substring inside a deeper-indented statement.
    if release:
        changes[-1]=("                measures[\n","                release_group(portfolio_quantities,aggregation_id,mitigated)\n                del damage,revenue_loss,costs_increase\n                measures[\n")
    return base.compile_variant(BASE_COMPANY,changes,{"observe":observe,"release_group":release_group})

OBSERVED_COMPANY=company_variant(False)
PLANNED_COMPANY=company_variant(True)

def timed(name,fn,*a,**kw):
    start=time.process_time()
    try: return fn(*a,**kw)
    finally: STAGES[name]+=time.process_time()-start

@contextmanager
def scope(req,calc,mode):
    COUNTS.clear(); STAGES.clear(); LIVE.clear()
    plan=make_plan(req,calc)
    with ExitStack() as stack:
        if type(calc) is CompanyRiskMeasureCalculator:
            stack.enter_context(patch.object(CompanyRiskMeasureCalculator,"calculate_risk_measures",
                PLANNED_COMPANY if mode=="planned" and plan.enabled else OBSERVED_COMPANY))
        target=NATIVE_DRILL
        if mode=="planned" and plan.enabled:
            if plan.drill=="none":
                def skip(*a,**kw):
                    COUNTS["skipped_drill"]+=1
                    return {}
                target=skip
            elif plan.drill=="damage":
                target=functools.partial(damage_drill,plan)
        for name in ("_classify_impacts","_build_acute_structures","_build_chronic_arrays","_run_simulation","_summarise_results","_asset_level_drilldown"):
            fn=target if name=="_asset_level_drilldown" else getattr(ia,name)
            stack.enter_context(patch.object(ia,name,functools.partial(timed,name,fn)))
        for name in ("_compile_asset_financial_impacts","_compile_portfolio_impacts","_compile_asset_impacts"):
            fn=getattr(base.requests,name)
            stack.enter_context(patch.object(base.requests,name,functools.partial(timed,name,fn)))
        yield plan
    assert CompanyRiskMeasureCalculator.calculate_risk_measures is BASE_COMPANY
    assert ia._asset_level_drilldown is NATIVE_DRILL

class CustomCompany(CompanyRiskMeasureCalculator):
    pass

def build(case,n):
    lat=[22.30224,22.31150,22.45022,22.27034]
    lon=[114.18670,114.17774,114.02882,114.19268]
    hm=base.ZarrHazardModel(scenario_year_resolver=base.resolve_exact_year,
        resource_selector=base.get_default_hazard_resource_selector(),store=base.create_store(lat,lon))
    factory=base.VulnerabilityModelSelectorFactory(config=base.VulnerabilityModelSelectorFactory.embedded_vulnerability_config())
    selector=factory.vulnerability_model_selector(hazard_scope={base.RiverineInundation:None})
    def insurance(asset,hazard,quantity):
        return SectoralInsuranceData(uptake=.7,deductable=.1,limit=.8)
    kwargs=dict(n_events=4096,event_batch_sz=256)
    if case=="insured":
        kwargs.update(insurance_provider=insurance,downtime_config=[DowntimeConfigItem(
            asset_class="ManufacturingAsset",asset_identifier="",points_x=[0.,.2,.5,1.],points_y=[0.,.02,.5,.52])])
    calc=(CustomCompany if case=="custom" else CompanyRiskMeasureCalculator)(**kwargs)
    specs={
      "summary":None,"mean":(["mean"],["damage"]),
      "rp":(["20y","500y","semi_std_dev"],["damage"]),
      "mixed":(["mean","100y","semi_std_dev"],["damage","disruption/revenue"]),
      "insured":(["mean"],["damage","disruption/revenue"]),
      "custom":(["mean"],["damage"])}
    spec=specs[case]
    req=base.AssetImpactRequest(assets=base.Assets(items=[
        base.APIAsset(id=f"a{i:06}",occupancy_code=1050 if i%2==0 else 2000,
          latitude=lat[i%4],longitude=lon[i%4],aggregation_id=None if i%13==0 else f"g{i//8:05}",
          financial=FinancialDetails(revenue_attrib=70.+i%11,total_insurable_value=80.+i%17))
        for i in range(n)]),scenarios=["ssp585","historical"],years=[2050],
        include_asset_level=case in ("rp","mixed"),include_measures=True,include_calc_details=case=="rp",
        use_case_id="company",calc_settings=base.CalcSettings(hazard_scope="RiverineInundation",include_mitigated=case=="insured"),
        measures_specification=base.AssetMeasuresSpecification(measure_ids=spec[0],quantity_types=spec[1]) if spec else None)
    def run(mode):
        with scope(req,calc,mode) as plan:
            res=base.requests._get_asset_impacts(req,hm,selector,portfolio_measure_calculator=calc)
            doc=json.loads(res.model_dump_json())
            meta=dict(plan=plan.__dict__,counts=dict(COUNTS),stages=dict(STAGES),live=list(LIVE))
        return doc,meta
    return run

def check(a):
    run=build(a.case,a.assets)
    x,b=run("baseline"); y,p=run("planned")
    err=base.compare(base.canonical(x),base.canonical(y))
    assert x["portfolio_impacts"] and x["risk_measures"],"fixture did not produce portfolio data"
    assert any((v.get("impact_mean") or 0)>0 for v in x["portfolio_impacts"]),"fixture has no positive impact"
    c=p["counts"]
    if a.case in ("summary","mean","rp","mixed"):
        assert c.get("released_arrays",0)>0 and c.get("released_bytes",0)>0,c
        assert all(v["bytes"]==0 for v in p["live"] if v["stage"]=="after_scores"),p
        assert any(v["bytes"]>0 for v in b["live"] if v["stage"]=="after_scores"),b
    if a.case=="summary": assert c.get("skipped_drill",0)>0,c
    if a.case=="mean":
        assert c.get("damage_mean",0)>0 and not c.get("damage_rp",0) and not c.get("damage_semi",0),c
    if a.case=="rp":
        assert c.get("damage_rp",0)>0 and c.get("damage_semi",0)>0 and not c.get("damage_mean",0),c
    if a.case in ("mixed","insured","custom"):
        assert not c.get("selective_drill",0) and not c.get("skipped_drill",0),c
    if a.case in ("insured","custom"): assert not p["plan"]["enabled"] and not c,c
    if a.case=="insured": assert any(v["key"]["mitigated"] for v in x["portfolio_impacts"]), "net insurance path absent"
    return dict(error=err,baseline=b,planned=p,portfolio_keys=len(x["portfolio_impacts"]))

def main(a):
    if a.measure:
        run=build(a.case,a.assets)
        cpu=time.process_time(); wall=time.perf_counter()
        doc,meta=run(a.measure)
        print("MEASURE "+json.dumps(dict(cpu=time.process_time()-cpu,wall=time.perf_counter()-wall,
                                          rss_kib=base.hwm(),**meta)),flush=True)
        return
    results=defaultdict(list)
    if not a.check_only:
        for mode in ("baseline","planned","planned","baseline","baseline","planned"):
            p=subprocess.run([sys.executable,__file__,"--case",a.case,"--assets",str(a.assets),"--measure",mode],capture_output=True,text=True)
            if p.returncode: print(p.stdout,p.stderr);p.check_returncode()
            j=json.loads(next(l[8:] for l in p.stdout.splitlines() if l.startswith("MEASURE ")))
            results[mode].append(j)
            print("TRIAL "+json.dumps(dict(mode=mode,**j)),flush=True)
    evidence=check(a)
    med={k:{m:statistics.median(i[m] for i in v) for m in ("cpu","wall","rss_kib")} for k,v in results.items()}
    stages={k:{s:statistics.median(i["stages"].get(s,0) for i in v) for s in v[0]["stages"]} for k,v in results.items()}
    report=dict(case=a.case,assets=a.assets,median=med,stages=stages,runs=results,**evidence)
    print("RESULT "+json.dumps(report),flush=True)
    a.out.mkdir(parents=True,exist_ok=True)
    (a.out/f"{a.case}.json").write_text(json.dumps(report,indent=2))

if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("--case",choices=("summary","mean","rp","mixed","insured","custom"),required=True)
    p.add_argument("--assets",type=int,required=True)
    p.add_argument("--measure",choices=("baseline","planned"))
    p.add_argument("--check-only",action="store_true")
    p.add_argument("--out",type=Path,default=Path("evidence"))
    main(p.parse_args())
