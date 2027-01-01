"""Direct native PortfolioRiskModel, native reader and actual custom callbacks.
No research subclass, no projection of impact details, explicit scope sink only.
"""
import argparse, contextlib, hashlib, json, os, resource, time
import numpy as np
from physrisk.kernel import d2_execution as d2
from physrisk.kernel import d2_snapshot as snapshot
from physrisk.kernel.assets import Asset
from physrisk.kernel.financial_model import EqualDistributionFinancialDataProvider
from physrisk.kernel.risk import PortfolioRiskModel
from physrisk.risk_models.portfolio_risk_model import CompanyRiskMeasureCalculator
from physrisk.risk_models.generic_risk_model import GenericScoreBasedRiskMeasures
from research_ideal_portfolio_integration import DOWNTIME,insurance
from research_phase5_integration import assets_for,models,data_fixture,make_hazard,SCENARIOS,YEARS,compare
from research_ideal_bounded_event_bench import digest
from research_spatial_sampling import chunks

def detail_digest(out):
    # Compare full details through native fixture oracle plus exact numeric bytes in this independent digest.
    h=hashlib.sha256()
    def put(value):
        if value is None:h.update(b"none");return
        if isinstance(value,np.ndarray):
            h.update(str((value.dtype.str,value.shape)).encode());h.update(value.tobytes());return
        h.update(repr(value).encode())
    for k,rows in out[0].items():
        put((k.asset.id,k.hazard_type.__name__,k.scenario,k.key_year))
        for row in rows:
            for v in (row.impact,row.event,row.vulnerability,*((row.hazard_data or []))):
                if v is None:put(None);continue
                put(type(v).__name__)
                for name in ("impact_bin_edges","probabilities","prob","prob_matrix","intensities","return_periods","parameter_defns","parameters","path","units","empty_reason"):
                    if hasattr(v,name):
                        x=getattr(v,name)
                        if not callable(x):put(name);put(x)
    return h.hexdigest()

def run(n,events,mode):
    aa=assets_for(n,False)
    for a in aa:a.sample_buffer=None;a.aggregation_id="region-"+str(int(a.id)%3)
    resources,entries=data_fixture();hazard,store=make_hazard(entries,resources,"native")
    selector,custom=models(False)
    risk=PortfolioRiskModel(hazard.model,selector,{Asset:GenericScoreBasedRiskMeasures()},
        CompanyRiskMeasureCalculator(n_events=events,event_batch_sz=250,insurance_provider=insurance,downtime_config=DOWNTIME))
    assert type(risk) is PortfolioRiskModel
    os.environ["PHYSRISK_D2_NATIVE"]="0" if mode=="native" else "1"
    d2.STATS.clear();os.environ["PHYSRISK_D2_PROFILE"]="1";snapshot.PHASES.clear()
    with (snapshot.snapshot_output() if mode=="snapshot" else d2.scope_output() if mode=="sink" else contextlib.nullcontext()):
        t=time.process_time();w=time.perf_counter()
        out=risk.calculate_risk_measures(aa,SCENARIOS,YEARS,EqualDistributionFinancialDataProvider(),include_mitigated=True)
        met=dict(mode=mode,n=n,events=events,cpu=time.process_time()-t,wall=time.perf_counter()-w,
            rss_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,**chunks(store),custom_calls=custom.details_calls,
            impacts=sum(len(v) for v in out[0].values()),measures=len(out[1]),quantities=sum(len(v) for v in out[2].values()),
            stats=dict(d2.STATS),phases=snapshot.PHASES)
        met["digest"]=digest(out);met["details"]=detail_digest(out)
        if mode=="native":assert not d2.STATS
        else:
            assert d2.STATS["native_portfolio_completed"]==1 and d2.STATS["bounded_event_completed"]>0 and d2.STATS["severity_tiles"]>0
            if mode in ("sink","snapshot"):assert d2.STATS["scope_output_scopes"]==len(out[2]) and d2.STATS["scope_output_rows"]==met["quantities"]
            else:assert type(out[2]) is dict
            if mode=="snapshot":assert isinstance(out[0],snapshot.Snapshot) and isinstance(out[1],snapshot.Snapshot) and d2.STATS["impact_scoped_reads"]>0
            else:assert type(out[0]) is dict and type(out[1]) is dict
        print("NATIVE_D2_WORKER",json.dumps(met),flush=True)
if __name__=="__main__":
    p=argparse.ArgumentParser();p.add_argument("--n",type=int,default=64);p.add_argument("--events",type=int,default=1001);p.add_argument("--mode",choices=("native","d2","sink","snapshot"),required=True)
    a=p.parse_args();run(a.n,a.events,a.mode)
