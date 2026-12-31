"""Same-output comparison of planned and native financial simulation.
All core D reader/impact work held constant. No production dispatch.
"""
import argparse
from contextlib import contextmanager
from collections import Counter
import hashlib
import json
import statistics
import subprocess
import sys
import time

def worker(n,events,mode):
    import numpy as np
    from physrisk.kernel import impact_aggregator as agg
    from research_ideal_convergence import build_assets,run
    from research_ideal_event_plan import enable,STATS,NATIVE,EventPlan
    from research_ideal_bounded_event import enable as tiled
    stats=Counter()
    @contextmanager
    def native():
        def timed(*a,**kw):
            start=time.process_time()
            try:return NATIVE(*a,**kw)
            finally:stats["simulation_cpu"]+=time.process_time()-start
        agg._run_simulation=timed
        try:yield
        finally:agg._run_simulation=NATIVE
    aa=build_assets(n)
    original=EventPlan.fill_batch
    def measured(self,n,*args):
        STATS["max_amount_bytes"]=max(STATS["max_amount_bytes"],len(self.aggs)*2*len(self.data.assets)*n*8)
        return original(self,n,*args)
    EventPlan.fill_batch=measured
    with (native() if mode=="native" else enable() if mode=="planned" else tiled(int(mode[4:]))):
        out,m=run(aa,"compact",events=events)
        if mode!="native":
            stats=STATS.copy()
            assert stats["prepared"]==5 and not stats["fallback"],stats
            assert stats["batches"] and stats["event_hazard_rows"],stats
            if mode.startswith("tile"):
                assert stats["max_tile_rows"]<=int(mode[4:]) and stats["tile_batches"]>=stats["batches"]
    EventPlan.fill_batch=original
    with open("/proc/self/status") as f:
        m["vm_hwm_kib"]=int(next(l for l in f if l.startswith("VmHWM:")).split()[1])
    m["plan_stats"]=dict(stats);m["simulation_cpu"]=stats["simulation_cpu"]
    m["mode"]=mode;m["events"]=events
    m["digest"]=digest(out)
    print("WORKER",json.dumps(m),flush=True)

def digest(out):
    import numpy as np
    from enum import Enum
    from physrisk.kernel.assets import Asset
    from physrisk.kernel.impact_distrib import EmptyImpactDistrib
    h=hashlib.sha256()
    def key(x):
        if isinstance(x,Asset):return ["asset",x.id]
        if isinstance(x,type):return ["type",x.__module__,x.__name__]
        if isinstance(x,Enum):return x.value
        if isinstance(x,(tuple,list)):return [key(y) for y in x]
        return x
    def token(x):
        h.update(json.dumps(key(x),sort_keys=True,default=str).encode()+b"\n")
    def num(x):
        if x is None:token(None);return
        a=np.asarray(x,dtype="<f8")
        token(a.shape);h.update(a.tobytes())
    def order(d):return sorted(d,key=lambda x:json.dumps(key(x),sort_keys=True,default=str))
    impacts,measures,quantities=out
    for k in order(impacts):
        token(k)
        for r in impacts[k]:
            v=r.impact;token(type(v).__name__)
            if isinstance(v,EmptyImpactDistrib):token(v.empty_reason)
            else:
                token([v.hazard_type,v.hazard_indicator_id,v.impact_type,list(v.path)])
                num(v.impact_bin_edges);num(v.probabilities)
    for k in order(measures):
        token(k);v=measures[k];token(v.score);num(v.measure_0);num(v.measure_1)
        token(v.definition.model_dump(mode="json") if hasattr(v.definition,"model_dump") else str(v.definition))
    for k in order(quantities):
        token(k)
        for kk in order(quantities[k]):
            token(kk);v=quantities[k][kk];num(v.values);num(v.exceedance_curve.values)
            num(v.exceedance_curve.probs);num(v.mean);num(v.semi_standard_deviation);token(v.semi_standard_deviation_approximate)
    return h.hexdigest()

def smoke():
    import numpy as np
    from research_ideal_convergence import build_assets,run
    from research_ideal_portfolio_integration import compare,compare_quantity,Financials,DOWNTIME,insurance
    from research_ideal_event_plan import STATS
    from research_ideal_bounded_event import enable as tile_enable,check_rng
    from functools import partial
    check_rng();enable=partial(tile_enable,17)
    from physrisk.kernel import impact_aggregator as agg
    from physrisk.kernel.financial_model import DefaultFinancialModel
    aa=build_assets(64)
    # Non-divisible final batch and exact aggregate event values (not just tail curves).
    a,ma=run(aa,"compact",events=1001)
    with enable(): b,mb=run(aa,"compact",events=1001);stats=STATS.copy()
    report=compare(a,b);assert stats["prepared"]==5 and not stats["fallback"],stats
    assert digest(a)==digest(b),(digest(a),digest(b))
    assert ma["chunk_gets"]==mb["chunk_gets"]
    print("PARITY",json.dumps(dict(report=report,stats=dict(stats),digest=digest(a))),flush=True)
    fin=DefaultFinancialModel(Financials(),DOWNTIME)
    for ins in (None,insurance):
        for scenario,year in (("historical",None),("ssp585",2050)):
            kws=dict(n_events=1001,event_batch_sz=250,insurance_provider=ins,retain_event_values=True)
            qa=agg.aggregate_impacts(a[0],fin,scenario,year,**kws)
            with enable():qb=agg.aggregate_impacts(a[0],fin,scenario,year,**kws);stats=STATS.copy()
            assert stats["prepared"]==1 and not stats["fallback"],stats
            assert list(qa)==list(qb)
            retained=0
            for k,u in qa.items():
                v=qb[k];compare_quantity(u,v)
                if u.values is not None:
                    np.testing.assert_array_equal(u.values,v.values)
                    np.testing.assert_array_equal(np.signbit(u.values),np.signbit(v.values))
                    retained+=1
                np.testing.assert_array_equal(u.exceedance_curve.values,v.exceedance_curve.values)
                np.testing.assert_array_equal(u.exceedance_curve.probs,v.exceedance_curve.probs)
                np.testing.assert_array_equal(u.mean,v.mean)
                np.testing.assert_array_equal(u.semi_standard_deviation,v.semi_standard_deviation)
            assert retained>0
            print("FULL_EVENT",json.dumps(dict(scenario=scenario,insured=ins is not None,quantities=len(qa),retained=retained,stats=dict(stats))),flush=True)
    # Arbitrary callback must execute unchanged, never absorbed into static table.
    calls=[]
    def dynamic(asset,h,q):
        calls.append((asset.id,h.__name__,q.value));return insurance(asset,h,q)
    kws=dict(n_events=501,event_batch_sz=250,insurance_provider=dynamic,retain_event_values=True)
    qa=agg.aggregate_impacts(a[0],fin,"ssp585",2050,**kws);before=list(calls);calls.clear()
    with enable():qb=agg.aggregate_impacts(a[0],fin,"ssp585",2050,**kws);stats=STATS.copy()
    assert stats["fallback"]==1 and not stats["prepared"] and len(before)>0 and before==calls
    assert set(qa)==set(qb)
    for k,u in qa.items():compare_quantity(u,qb[k])
    print("FALLBACK",json.dumps(dict(callback_calls=len(calls),stats=dict(stats))),flush=True)

def bench(n,events,repeats,modes):
    # Lightweight parent; no prior same-process parity memory allocations.
    rows={m:[] for m in modes}
    for i in range(repeats):
        order=modes[i%len(modes):]+modes[:i%len(modes)]
        for mode in order:
            p=subprocess.run([sys.executable,__file__,"--worker",mode,"--n",str(n),"--events",str(events)],capture_output=True,text=True)
            if p.returncode:raise RuntimeError(p.stdout+p.stderr)
            line=next(l for l in p.stdout.splitlines() if l.startswith("WORKER "))
            d=json.loads(line[7:]);rows[mode].append(d)
            print(line,flush=True)
    for k in ("digest","chunk_gets","unique_chunks","impact_rows","measures","quantities"):
        vals={r[k] for rr in rows.values() for r in rr}
        assert len(vals)==1,(k,vals)
    print("BENCH",json.dumps(dict(n=n,events=events,**{m:dict(**{k:statistics.median(r[k] for r in rr) for k in ("cpu","wall","impact_cpu","simulation_cpu","vm_hwm_kib")},trials=rr) for m,rr in rows.items()})),flush=True)
if __name__=="__main__":
    p=argparse.ArgumentParser();p.add_argument("--smoke",action="store_true");p.add_argument("--worker",choices=("native","planned","tile128","tile512"));p.add_argument("--n",type=int,default=2048);p.add_argument("--events",type=int,default=2000);p.add_argument("--repeats",type=int,default=2);p.add_argument("--modes",default="native,planned,tile512,tile128")
    a=p.parse_args()
    if a.smoke:smoke()
    elif a.worker:worker(a.n,a.events,a.worker)
    else:bench(a.n,a.events,a.repeats,a.modes.split(","))
