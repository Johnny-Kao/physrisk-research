"""Phase 5b: native downstream portfolio consumer and external hazard extension.
Keep the existing financial simulation, event generator and output ownership.
"""
import json
import logging
import numpy as np
from physrisk.kernel.financial_model import DefaultFinancialModel, EqualDistributionFinancialDataProvider
from physrisk.kernel.impact import AssetImpactResult, calculate_impacts
from physrisk.kernel.impact_aggregator import aggregate_impacts
from physrisk.kernel.hazard_model import HazardModel, HazardEventDataResponse, HazardParameterDataResponse
from physrisk.kernel.hazards import Wind, RiverineInundation
from research_phase5_integration import assets_for, data_fixture, get_run, compare, models, Plan, semantic_key, SCENARIOS, YEARS
from research_typed_execution import execute

def verify_portfolio():
    assets=assets_for(64,True)
    for a in assets: a.aggregation_id="A" if int(a.id)%2 else "B"
    resources,entries=data_fixture()
    detailed,info=get_run(assets,resources,entries,True,"union","details")
    projected,stats=get_run(assets,resources,entries,True,"union","distribution",32)
    compare(detailed,projected,"distribution")
    compatible={k:[AssetImpactResult(v) for v in rows] for k,rows in projected.items()}
    fm=DefaultFinancialModel(data_provider=EqualDistributionFinancialDataProvider(),downtime_config=[])
    n=0; max_mean=0.; max_event=0.; portfolio_n=0
    for scenario in SCENARIOS:
        for year in [None] if scenario=="historical" else YEARS:
            x=aggregate_impacts(detailed,fm,scenario,year,n_events=2048,event_batch_sz=256)
            y=aggregate_impacts(compatible,fm,scenario,year,n_events=2048,event_batch_sz=256)
            assert x.keys()==y.keys() and x
            for k,a in x.items():
                b=y[k]
                np.testing.assert_allclose(a.mean,b.mean,rtol=1e-10,atol=1e-12)
                np.testing.assert_allclose(a.semi_standard_deviation,b.semi_standard_deviation,rtol=1e-10,atol=1e-12)
                np.testing.assert_allclose(a.exceedance_curve.probs,b.exceedance_curve.probs,rtol=1e-10,atol=1e-12)
                np.testing.assert_allclose(a.exceedance_curve.values,b.exceedance_curve.values,rtol=1e-10,atol=1e-12)
                if a.values is None:
                    assert b.values is None
                else:
                    assert b.values is not None
                    np.testing.assert_allclose(a.values,b.values,rtol=1e-10,atol=1e-12)
                    max_event=max(max_event,float(np.max(np.abs(a.values-b.values))))
                max_mean=max(max_mean,abs(a.mean-b.mean))
                n+=1; portfolio_n+=int(k.asset is None)
    print("NATIVE_FINANCIAL_CONSUMER_PASS",json.dumps(dict(assets=len(assets),scenario_year_pairs=5,
          events_per_pair=2048,quantities=n,portfolio_quantities=portfolio_n,max_mean_error=max_mean,max_event_error=max_event,
          projected_stats=stats["stats"])),flush=True)

class IdentitySensitiveHazard(HazardModel):
    """Control: arbitrary external implementations can give each request object a
    distinct response, even when fields match; never collapse them in the kernel.
    """
    def __init__(self): self.calls=0; self.duplicates=0
    def get_hazard_data(self,requests):
        self.calls+=1
        self.duplicates=len(requests)-len({semantic_key(r) for r in requests})
        out={}
        for i,r in enumerate(requests):
            path=f"custom/{i}"
            if r.indicator_id=="flood_sop":
                out[r]=HazardParameterDataResponse(np.array([20.]),units="years",path=path)
            elif r.hazard_type is Wind:
                out[r]=HazardEventDataResponse(np.array([10.,20.,30.,40.]),np.array([20.,35.,50.,70.])+i%7,units="m/s",path=path)
            elif r.hazard_type is RiverineInundation:
                out[r]=HazardEventDataResponse(np.array([10.,20.,30.,40.]),np.array([.5,1.,2.,3.])+i%7/16.,units="m",path=path)
            else:
                out[r]=HazardParameterDataResponse(np.array([20.+i%7]),units="days/year",path=path)
        return out

def verify_external():
    assets=assets_for(12,False)
    h=IdentitySensitiveHazard(); s,c=models(False)
    ref=calculate_impacts(assets,h,s,scenarios=SCENARIOS,years=YEARS)
    h2=IdentitySensitiveHazard(); s2,c2=models(False); p=Plan()
    got,_=execute(assets,h2,s2,SCENARIOS,YEARS,"distribution",16,download=p.download)
    count,error=compare(ref,got,"distribution")
    assert count["valid"] and h.calls==h2.calls==1 and h.duplicates==h2.duplicates>0
    assert c.details_calls==c2.details_calls>0
    print("EXTERNAL_HAZARD_IDENTITY_PASS",json.dumps(dict(rows=count,duplicates=h.duplicates,
          custom_calls=c2.details_calls,max_mean_error=error,lifetime=p.stats())),flush=True)

if __name__=="__main__":
    logging.disable(logging.CRITICAL)
    verify_external()
    verify_portfolio()
    print("PHASE5_DOWNSTREAM_PASS",flush=True)
