"""Portfolio-level decision batch: exact simulation output, unchanged upstream."""
import inspect
import json
import os
import resource
import subprocess
import sys
import textwrap
import time
from contextlib import ExitStack
from unittest.mock import patch
import numpy as np
from physrisk.kernel import impact_aggregator as ia
from physrisk.kernel.assets import Asset
from physrisk.kernel.curve import ExceedanceCurve
from physrisk.kernel.financial_model import DefaultFinancialModel
from physrisk.kernel.hazards import ChronicHeat, RiverineInundation, Wind
from physrisk.kernel.impact import AssetImpactResult, ImpactKey
from physrisk.kernel.impact_distrib import ImpactDistrib, ImpactType
from physrisk.kernel.insurance_model import SectoralInsuranceData
from tests.risk_models.test_portfolio_models import TestFinancialDataProvider

BASE = ia._run_simulation
SAMPLE = ExceedanceCurve.get_samples
CASES = {
    "sparse": (3000, .01, 0., 4096, 256, False),
    "moderate": (3000, .1, 0., 4096, 256, False),
    "dense": (1000, 1., 0., 4096, 256, False),
    "chronic": (3000, 0., 1., 4096, 256, False),
    "mixed": (2000, .1, .25, 4096, 256, False),
    "insured": (800, .1, .25, 4096, 256, True),
    "large": (10000, .01, 0., 50000, 1000, False),
    "zero": (100, 0., 0., 512, 128, False),
    "negative_cap": (100, .1, .25, 512, 128, False),
}
def workload(name):
    n, active, chronic, events, batch, insured = CASES[name]
    impacts = {}
    for i in range(n):
        asset = Asset(id=f"a{i:07}", latitude=0., longitude=0., aggregation_id=str(i%4))
        for hazard in (RiverineInundation, Wind):
            edges = np.array([.1,.2,.4,.8]) if i < n*active else np.array([0.,0.])
            probs = np.array([.005,.004,.001]) if i < n*active else np.array([0.])
            key = ImpactKey(asset=asset,hazard_type=hazard,scenario="ssp585",key_year=2050)
            impacts[key] = [AssetImpactResult(impact=ImpactDistrib(hazard,edges,probs,""))]
        if i < n*chronic:
            for scenario,year,value in [("historical",None,.1),("ssp585",2050,.05 if i%3==0 else .2)]:
                key = ImpactKey(asset=asset,hazard_type=ChronicHeat,scenario=scenario,key_year=year)
                impacts[key] = [AssetImpactResult(impact=ImpactDistrib(ChronicHeat,[value,value],[1.],"",impact_type=ImpactType.disruption))]
    class Provider(TestFinancialDataProvider):
        def total_insurable_value(self,asset,currency):
            return -100. if name=="negative_cap" and asset.id.endswith("9") else 100.
        def revenue_attributable_to_asset(self,asset,currency):
            return -200. if name=="negative_cap" and asset.id.endswith("9") else 200.
    def insurance(asset,hazard,quantity):
        return SectoralInsuranceData(uptake=.5,deductable=.1,limit=.8)
    fm = DefaultFinancialModel(data_provider=Provider(),downtime_config=[])
    return lambda: ia.aggregate_impacts(impacts,fm,"ssp585",2050,n_events=events,event_batch_sz=batch,insurance_provider=insurance if insured else None)

def cap_candidate(direct):
    source=textwrap.dedent(inspect.getsource(BASE))
    start=source.index("        for aggs in all_aggs:\n            # chronic impacts")
    cap=source.index("            # cap per-asset totals",start)
    end=source.index("        if (event_end //",cap)
    original=source[cap:end]
    # First batch is unchanged: preserves all result keys, contribution records and order.
    # Pool-key existence is invariant across later batches: the same acute/chronic inputs
    # are processed each time, regardless of sampled loss values.
    schedule="""                plan = []
                for qt, caps in [(QuantityType.DAMAGE, asset_tiv),
                                 (QuantityType.REVENUE_LOSS, asset_revenue),
                                 (QuantityType.COSTS_INCREASE, asset_revenue)]:
                    for asset in inputs.all_assets:
                        key = RiskQuantityKey(quantity=qt, asset=asset)
                        cap_value = caps[asset]
                        if key in aggs.by_asset_batch.aggregation_pools or not cap_value >= 0:
                            target = RiskQuantityKey(quantity=qt, aggregation_id=asset.aggregation_id)
                            plan.append((asset, qt, key, cap_value, aggs.portfolio.aggregation_pools[target]))
                cap_plans[aggs] = plan
"""
    follow="""            else:
                for asset, qt, key, cap_value, target in cap_plans[aggs]:
                    capped = np.minimum(aggs.by_asset_batch.aggregation_pools.get(key, zero_scalar),cap_value)
"""
    if direct:
        follow+="                    target[event_start:event_end] += capped\n"
    else:
        follow+="                    aggs.portfolio.aggregate(asset,None,qt,capped,slice=(slice(event_start,event_end),))\n"
    new="            if event_start == 0:\n"+textwrap.indent(original,"    ")+schedule+follow+"\n"
    source=source[:cap]+new+source[end:]
    marker="    # for a batch of events"
    source=source.replace(marker,"    cap_plans = {}\n    zero_scalar = np.array(0.0)\n"+marker,1)
    ns=dict(vars(ia))
    exec(compile(source,"<cap-prototype>","exec"),ns)
    return ns["_run_simulation"]

def sparse_sample(self,uniforms):
    if not isinstance(uniforms,np.ndarray) or uniforms.ndim!=1 or uniforms.dtype not in (np.dtype("float64"),np.dtype("float32")):
        return SAMPLE(self,uniforms)
    mask=uniforms > (1.0-self.probs[0])
    result=np.zeros(uniforms.shape,dtype=np.float64)
    result[mask]=np.interp(uniforms[mask],1.0-self.probs,self.values)
    return result

def deterministic(base):
    def run(inputs,financial_model,asset_tiv,asset_revenue,n_events=50000,event_batch_sz=1000,insurance_provider=None):
        if n_events>0 and event_batch_sz>0 and not inputs.all_acute_impacted_assets:
            # No acute random draws; chronic losses and caps are identical per event.
            # Keep public arrays and summary semantics, including gross and net keys.
            values=base(inputs,financial_model,asset_tiv,asset_revenue,1,1,insurance_provider)
            return {k:np.repeat(v,n_events) for k,v in values.items()}
        return base(inputs,financial_model,asset_tiv,asset_revenue,n_events,event_batch_sz,insurance_provider)
    return run

def context(mode):
    stack=ExitStack()
    base=cap_candidate(mode in ("L2","L4","L6")) if mode in ("L1","L2","L4","L6") else BASE
    if mode in ("L5","L6"):
        base=deterministic(base)
    stack.enter_context(patch.object(ia,"_run_simulation",base))
    if mode in ("L3","L4","L6"):
        stack.enter_context(patch.object(ExceedanceCurve,"get_samples",sparse_sample))
    return stack

def equal(a,b):
    assert list(a)==list(b), "result keys/order differ"
    for k in a:
        x,y=a[k],b[k]
        np.testing.assert_array_equal(x.values,y.values)
        np.testing.assert_array_equal(x.exceedance_curve.values,y.exceedance_curve.values)
        np.testing.assert_array_equal(x.exceedance_curve.probs,y.exceedance_curve.probs)
        np.testing.assert_equal(x.mean,y.mean)
        np.testing.assert_equal(x.semi_standard_deviation,y.semi_standard_deviation)

def measure(mode,name):
    run=workload(name)
    with context(mode):
        start=time.perf_counter()
        result=run()
        elapsed=time.perf_counter()-start
    print("MEASURE "+json.dumps({"seconds":elapsed,"peak_rss_kib":resource.getrusage(resource.RUSAGE_SELF).ru_maxrss}))

def rss(mode,name):
    proc=subprocess.run([sys.executable,__file__,"measure",mode,name],capture_output=True,text=True,check=True)
    return json.loads(next(s[8:] for s in proc.stdout.splitlines() if s.startswith("MEASURE ")))

def evaluate(mode):
    results=[]
    for name in CASES:
        try:
            run=workload(name)
            baseline=run()
            with context(mode):
                candidate=run()
            equal(baseline,candidate)
            del baseline,candidate
            times=[[],[]]
            for i in [0,1,1,0] if name=="large" else [0,1,1,0,1,0,0,1]:
                with context(mode if i else "L0"):
                    start=time.perf_counter()
                    result=run()
                    times[i].append(time.perf_counter()-start)
                    del result
            case={"case":name,"status":"PASS","baseline":times[0],"candidate":times[1],
                  "speedup":float(np.median(times[0])/np.median(times[1]))}
            if name in ("large","dense","chronic"):
                case["rss_baseline"]=rss("L0",name)
                case["rss_candidate"]=rss(mode,name)
            results.append(case)
        except Exception as exc:
            import traceback
            traceback.print_exc()
            results.append({"case":name,"status":"HOLD","error":repr(exc)})
        print(mode, json.dumps(results[-1]),flush=True)
    return results

if __name__=="__main__":
    if sys.argv[1]=="measure":
        measure(sys.argv[2],sys.argv[3])
    elif sys.argv[1]=="native":
        import pytest
        with context(sys.argv[2]):
            raise SystemExit(pytest.main(["-m","not live_data","-q","tests/risk_models/test_portfolio_models.py"]))
    else:
        mode=sys.argv[1]
        cases=evaluate(mode)
        os.makedirs("evidence",exist_ok=True)
        with open(f"evidence/{mode}.json","w") as f:
            json.dump({"mode":mode,"cases":cases},f,indent=2)
