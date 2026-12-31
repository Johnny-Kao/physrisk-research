"""Attribution only: exact converged D, no scientific or output changes.
Timed phase wrappers are coarse and disjoint; cProfile is separate diagnostic,
not a benchmark. Same corrected Union reader for both modes.
"""
import argparse
import cProfile
import functools
import json
import pstats
import time
from collections import defaultdict
from physrisk.kernel import impact_aggregator as agg
from physrisk.risk_models.portfolio_risk_model import CompanyRiskMeasureCalculator
from research_ideal_convergence import run, build_assets

def main():
    p=argparse.ArgumentParser()
    p.add_argument("--n",type=int,required=True)
    p.add_argument("--events",type=int,required=True)
    p.add_argument("--mode",choices=("native","compact"),required=True)
    p.add_argument("--profile",action="store_true")
    a=p.parse_args()
    phases=defaultdict(lambda: {"cpu":0.0,"wall":0.0,"calls":0})
    originals=[]
    def timed(obj,name,label):
        original=getattr(obj,name)
        @functools.wraps(original)
        def wrapped(*args,**kw):
            t=time.process_time();w=time.perf_counter()
            try:return original(*args,**kw)
            finally:
                v=phases[label];v["cpu"]+=time.process_time()-t
                v["wall"]+=time.perf_counter()-w;v["calls"]+=1
        originals.append((obj,name,original))
        setattr(obj,name,wrapped)
    timed(CompanyRiskMeasureCalculator,"calculate_risk_measures","company")
    for name in ("_classify_impacts","_build_acute_structures","_build_chronic_arrays",
                 "_run_simulation","_summarise_results","_asset_level_drilldown"):
        timed(agg,name,name)
    aa=build_assets(a.n)
    try:
        if a.profile:
            pr=cProfile.Profile(timer=time.process_time)
            pr.enable()
        _,m=run(aa,a.mode,events=a.events)
        if a.profile:pr.disable()
    finally:
        for obj,name,orig in reversed(originals):setattr(obj,name,orig)
    company=phases["company"]["cpu"]
    leaf=sum(x["cpu"] for k,x in phases.items() if k!="company")
    split={"impact":m["impact_cpu"],"asset_score_and_dispatch":m["cpu"]-m["impact_cpu"]-company,
           **{k:v["cpu"] for k,v in phases.items() if k!="company"},
           "company_other":company-leaf}
    assert all(v>=-0.02 for v in split.values()),split
    assert abs(sum(split.values())-m["cpu"])<1e-6
    assert phases["_run_simulation"]["calls"]==phases["_asset_level_drilldown"]["calls"]>0
    with open("/proc/self/status") as f:
        hwm=int(next(l for l in f if l.startswith("VmHWM:")).split()[1])
    print("COST",json.dumps(dict(events=a.events,profile=a.profile,metrics=m,phases=phases,split=split,vm_hwm_kib=hwm)),flush=True)
    if a.profile:
        # Only deterministic profiler rankings, not direct wall/CPU benchmarks.
        ps=pstats.Stats(pr)
        top=[]
        for (file,line,name),(cc,nc,tt,ct,_) in sorted(ps.stats.items(),key=lambda x:x[1][2],reverse=True)[:35]:
            top.append(dict(file=file.rsplit("/",3)[-1],line=line,name=name,calls=nc,self_cpu=tt,cum_cpu=ct))
        print("PROFILE_SELF",json.dumps(top),flush=True)
if __name__=="__main__":main()
