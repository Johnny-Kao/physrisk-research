"""Targeted contract falsification, using original and candidate simulation."""
import copy
import json
import os
import traceback
from collections import Counter
from unittest.mock import patch
import numpy as np
from physrisk.kernel import impact_aggregator as ia
from physrisk.kernel.assets import Asset
from physrisk.kernel.financial_model import DefaultFinancialModel
from physrisk.kernel.hazards import RiverineInundation, Wind, ChronicHeat
from physrisk.kernel.impact import AssetImpactResult, ImpactKey
from physrisk.kernel.impact_distrib import ImpactDistrib, ImpactType
from physrisk.kernel.insurance_model import SectoralInsuranceData
from physrisk.kernel.risk import QuantityType
from research_l1_qc import BASE, CANDIDATE

def exercise(fn, case):
    assets=[Asset(id=str(i),latitude=0.,longitude=0.,aggregation_id="a" if i<3 else "b") for i in range(6)]
    def normalize_key(k):
        return (k.quantity, assets.index(k.asset) if k.asset is not None else None,
                k.aggregation_id, k.hazard_type, k.mitigated)
    if case=="missing_ids":
        assets[4].id=None
        assets[5].id=None
        assets[4].aggregation_id=None
        assets[5].aggregation_id=None
    trace=[]
    counts=Counter()
    n_events=384
    batch=128
    class Provider:
        def total_insurable_value(self, asset, currency):
            trace.append(("tiv",asset.id,currency))
            counts["tiv"]+=1
            # Six initial TIV reads plus eight in the first insured batch.
            # Change an inactive asset during the second batch, after pruning.
            if counts["tiv"]==17:
                if case in ("mutable_group", "mutable_group_revert"):
                    assets[2].aggregation_id="new"
                    trace.append(("mutation",case,17))
                elif case=="mutable_group_existing":
                    assets[2].aggregation_id="b"
                    trace.append(("mutation",case,17))
                elif case=="mutable_active_group":
                    assets[0].aggregation_id="new"
                    trace.append(("mutation",case,17))
                elif case=="mutable_id":
                    assets[2].id="changed"
                    trace.append(("mutation",case,17))
            if case=="mutable_group_revert" and counts["tiv"]==25:
                assets[2].aggregation_id="a"
                trace.append(("mutation",case,25))
            if case=="nan_cap" and asset is assets[2]:
                return float("nan")
            if case=="negative_zero_cap" and asset is assets[2]:
                return -0.0
            if case=="negative_cap" and asset is assets[2]:
                return -100.
            return 100.+counts["tiv"]%7 if case=="stateful" else 100.
        def revenue_attributable_to_asset(self, asset,currency):
            trace.append(("revenue",asset.id,currency))
            counts["revenue"]+=1
            if case=="inf_cap" and asset is assets[2]:
                return float("inf")
            if case=="negative_inf_cap" and asset is assets[2]:
                return -float("inf")
            return 200.+counts["revenue"]%9 if case=="stateful" else 200.
    class Model(DefaultFinancialModel):
        def frac_damage_to_restoration_cost_and_revenue_loss(self,asset,impact,currency):
            trace.append(("damage",asset.id,currency,tuple(impact)))
            loss, revenue=super().frac_damage_to_restoration_cost_and_revenue_loss(asset,impact,currency)
            if case=="custom_negative_loss":
                revenue=-loss*.01
            return loss,revenue
        def frac_disruption_to_revenue_loss(self,asset,impact,year,currency):
            trace.append(("disruption",asset.id,currency,year,tuple(impact)))
            return super().frac_disruption_to_revenue_loss(asset,impact,year,currency)
    def insurance(asset,hazard,qt):
        counts["insurance"]+=1
        if case=="mutable_insurance" and counts["insurance"]==9:
            assets[2].aggregation_id="new"
            trace.append(("mutation",case,9))
        trace.append(("insurance",asset.id,hazard.__name__,qt))
        return SectoralInsuranceData(uptake=(counts["insurance"]%5)/4 if case=="stateful" else .5,deductable=.05,limit=.7)
    fm=Model(data_provider=Provider(),downtime_config=[])
    impacts={}
    for i,a in enumerate(assets):
        for h in [RiverineInundation,Wind]:
            entries=[AssetImpactResult(impact=ImpactDistrib(h,[0.,.5] if i in (0,3) else [0.,0.],[.4] if i in (0,3) else [0.],""))]
            if i==0:
                entries.append(AssetImpactResult(impact=ImpactDistrib(h,[0.,.4],[.3],"",impact_type=ImpactType.disruption)))
            impacts[ImpactKey(asset=a,hazard_type=h,scenario="ssp585",key_year=2050)]=entries
        if case=="chronic" and i<3:
            for scenario,year,loss in [("historical",None,.1),("ssp585",2050,.05)]:
                impacts[ImpactKey(asset=a,hazard_type=ChronicHeat,scenario=scenario,key_year=year)]=[AssetImpactResult(impact=ImpactDistrib(ChronicHeat,[loss,loss],[1.],"",impact_type=ImpactType.disruption))]
    # Supply the identical ordered asset sequence to both executions. Asset has
    # identity-based hashing, so independent allocations otherwise change set order.
    classify=ia._classify_impacts
    def stable_classify(*args,**kwargs):
        all_assets,acute,curves,chronic=classify(*args,**kwargs)
        return sorted(all_assets,key=lambda a:assets.index(a)),acute,curves,chronic
    raw={}
    contribution_records=[]
    original_results=ia._SimulationAggregators.results
    def capture_results(self,mitigated):
        contribution_records.append((mitigated,{normalize_key(k):set(v) for k,v in self.portfolio.aggregation_pool_contribs.items()}))
        return original_results(self,mitigated)
    def capture(*args,**kwargs):
        result=fn(*args,**kwargs)
        raw.update({normalize_key(k):v.copy() for k,v in result.items()})
        return result
    error=None
    result={}
    with patch.object(ia,"_classify_impacts",stable_classify),patch.object(ia,"_run_simulation",capture),patch.object(ia._SimulationAggregators,"results",capture_results):
        try:
            result=ia.aggregate_impacts(impacts,fm,"ssp585",2050,n_events=n_events,event_batch_sz=batch,insurance_provider=insurance)
        except Exception as exc:
            error=(type(exc).__name__,str(exc))
    return raw,trace,contribution_records,error,{normalize_key(k):v for k,v in result.items()}

def compare(case):
    a,at,ac,ae,ar=exercise(BASE,case)
    b,bt,bc,be,br=exercise(CANDIDATE,case)
    checks={}
    checks["provider_trace"]=at==bt
    if case.startswith("mutable_"):
        expected=2 if case=="mutable_group_revert" else 1
        checks["mutation_exercised"]=sum(t[0]=="mutation" for t in at)==expected and sum(t[0]=="mutation" for t in bt)==expected
    checks["exception"]=ae==be
    checks["raw_keys_order"]=list(a)==list(b)
    checks["contributions"]=ac==bc
    checks["result_keys_order"]=list(ar)==list(br)
    try:
        for k in a:
            np.testing.assert_array_equal(a[k],b[k])
            zero = a[k] == 0
            np.testing.assert_array_equal(np.signbit(a[k][zero]),np.signbit(b[k][zero]))
        for k in ar:
            x,y=ar[k],br[k]
            np.testing.assert_array_equal(x.values,y.values)
            np.testing.assert_array_equal(x.exceedance_curve.values,y.exceedance_curve.values)
            np.testing.assert_equal(x.mean,y.mean)
            np.testing.assert_equal(x.semi_standard_deviation,y.semi_standard_deviation)
        checks["numeric"]=True
    except (AssertionError,KeyError):
        checks["numeric"]=False
    return {"case":case,"checks":checks,"status":"PASS" if all(checks.values()) else "MISMATCH","baseline_error":ae,"candidate_error":be,"baseline_only_keys":[str(k) for k in a.keys()-b.keys()],"candidate_only_keys":[str(k) for k in b.keys()-a.keys()]}

if __name__=="__main__":
    results=[]
    for case in ["stateful","custom_negative_loss","nan_cap","inf_cap","negative_inf_cap","negative_cap","negative_zero_cap","missing_ids","chronic","mutable_group","mutable_group_existing","mutable_id","mutable_group_revert","mutable_active_group","mutable_insurance"]:
        try:
            result=compare(case)
        except Exception as exc:
            traceback.print_exc()
            result={"case":case,"status":"TEST_ERROR","error":repr(exc)}
        results.append(result)
        print(json.dumps(result),flush=True)
    os.makedirs("evidence",exist_ok=True)
    with open("evidence/extension-contracts.json","w") as f:
        json.dump(results,f,indent=2)
    if any(r["status"] != "PASS" for r in results):
        raise SystemExit(1)
