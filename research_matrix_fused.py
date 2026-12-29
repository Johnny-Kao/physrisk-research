"""Research only: packed curve representation and fused sampling/reduction."""
import argparse
from collections import defaultdict
from contextlib import ExitStack
import functools
import json
from pathlib import Path
import statistics
import subprocess
import sys
import time
from unittest.mock import patch
import numpy as np
import research_matrix_simulation as phase3
from research_matrix_simulation import ia, BASE, COUNTS, QT, K, DefaultFinancialModel, EqualDistributionFinancialDataProvider
from numba import njit

@njit(cache=True,inline="always")
def sample_scalar(q, offsets, x, y, slope, row):
    start=offsets[row]
    end=offsets[row+1]
    if start==end or q<=x[start]:
        return 0.0
    if q>=x[end-1]:
        return y[end-1]
    lo=start
    hi=end
    while lo<hi:
        mid=(lo+hi)//2
        if x[mid]<=q:
            lo=mid+1
        else:
            hi=mid
    k=lo-1
    return y[k]+slope[k]*(q-x[k])

@njit(cache=True)
def hazard_kernel(u,idx,groups,tiv,revenue,dp,rp,damage_total,rev_total,h_damage,h_rev):
    for i in range(len(idx)):
        a=idx[i]
        g=groups[i]
        for j in range(u.shape[1]):
            q=np.float64(u[i,j])
            d=sample_scalar(q,dp[0],dp[1],dp[2],dp[3],i)*tiv[a]
            r=sample_scalar(q,rp[0],rp[1],rp[2],rp[3],i)*revenue[a]
            damage_total[a,j]+=d
            rev_total[a,j]+=r
            h_damage[g,j]+=d
            h_rev[g,j]+=r

@njit(cache=True)
def cap_kernel(groups,tiv,revenue,chronic,damage_total,rev_total,p_damage,p_rev,p_cost):
    for a in range(len(groups)):
        g=groups[a]
        for j in range(damage_total.shape[1]):
            r=rev_total[a,j]
            for h in range(chronic.shape[0]):
                r+=chronic[h,a]
            p_damage[g,j]+=min(damage_total[a,j],tiv[a])
            p_rev[g,j]+=min(r,revenue[a])
            p_cost[g,j]+=min(0.0,revenue[a])

def pack(curves,attr):
    offsets=[0]
    x=[]; y=[]; slopes=[]
    for c in curves:
        pair=getattr(c,attr)
        if pair is not None:
            ec=pair[1]
            xp=np.asarray(1.-ec.probs,dtype=np.float64)
            yp=np.asarray(ec.values,dtype=np.float64)
            if not (np.isfinite(xp).all() and np.isfinite(yp).all() and np.all(np.diff(xp)>=0)):
                return None
            dx=np.diff(xp); dy=np.diff(yp)
            s=np.divide(dy,dx,out=np.zeros_like(dx),where=dx!=0)
            x.extend(xp); y.extend(yp); slopes.extend(s); slopes.append(0.)
        offsets.append(len(x))
    return (np.asarray(offsets,dtype=np.int64),np.asarray(x,dtype=np.float64),
            np.asarray(y,dtype=np.float64),np.asarray(slopes,dtype=np.float64))

STAGES=defaultdict(float)
def timed(name,fn,*args,**kwargs):
    start=time.process_time()
    result=fn(*args,**kwargs)
    STAGES[name]+=time.process_time()-start
    return result

def init_jit():
    # Same dtype/layout as actual calls; compilation/cache startup paid explicitly.
    u=np.zeros((1,1),dtype=np.float32)
    idx=np.array([0],dtype=np.int64); cap=np.array([1.])
    curves=(np.array([0,2],dtype=np.int64),np.array([.95,1.]),np.array([0.,1.]),np.array([20.,0.]))
    d=np.zeros((1,1)); r=d.copy(); hd=d.copy(); hr=d.copy()
    hazard_kernel(u,idx,idx,cap,cap,curves,curves,d,r,hd,hr)
    cap_kernel(idx,cap,cap,np.zeros((1,1)),d,r,hd,hr,d.copy())

def fused(inputs,financial_model,asset_tiv,asset_revenue,n_events=50000,event_batch_sz=1000,insurance_provider=None):
    # Native fallback for insurance, custom financial models and downtime models.
    # An explicit supported subset; never silently approximate nonlinear downtime.
    if (insurance_provider is not None or type(financial_model) is not DefaultFinancialModel
        or type(financial_model.data_provider) is not EqualDistributionFinancialDataProvider
        or financial_model.downtime_config.models):
        COUNTS["simulation_fallback"]+=1
        return BASE(inputs,financial_model,asset_tiv,asset_revenue,n_events,event_batch_sz,insurance_provider)
    COUNTS["simulation_fused"]+=1
    all_assets=inputs.all_assets_list
    acute=inputs.all_acute_impacted_assets
    acute_set=set(acute)
    ids=list(dict.fromkeys(a.aggregation_id for a in all_assets))
    group={v:i for i,v in enumerate(ids)}
    acute_group=np.array([group[a.aggregation_id] for a in acute],dtype=int)
    tiv=np.array([asset_tiv[a] for a in acute])
    revenue=np.array([asset_revenue[a] for a in acute])
    chron=list(inputs.chronic_hazards_in_scope)
    chronic_by_asset={a:[float(inputs.chronic_impacts_sorted[h][i]) for h in chron] for i,a in enumerate(all_assets)}
    # Reuse native scalar aggregation contract, including zero-loss contributors.
    aggs=ia._SimulationAggregators(n_events)
    qts=(QT.DAMAGE,QT.REVENUE_LOSS,QT.COSTS_INCREASE)
    for a in all_assets:
        for h,c in zip(chron,chronic_by_asset[a]):
            aggs.by_hazard.aggregate(a,h,QT.REVENUE_LOSS,c)
        if a not in acute_set:
            for qt,cap in zip(qts,(asset_tiv,asset_revenue,asset_revenue)):
                total=sum(chronic_by_asset[a],0.) if qt==QT.REVENUE_LOSS else 0.
                aggs.portfolio.aggregate(a,None,qt,np.minimum(total,cap[a]))

    plans={}
    for h,curves in inputs.impacts_exceed_curves_sorted.items():
        indices=np.asarray(inputs.idx_in_all_acute_impacted_assets[h],dtype=np.int64)
        damage_plan=pack(curves,"damage"); disruption_plan=pack(curves,"disruption")
        if damage_plan is None or disruption_plan is None:
            COUNTS["simulation_fallback"]+=1
            return BASE(inputs,financial_model,asset_tiv,asset_revenue,n_events,event_batch_sz,insurance_provider)
        plans[h]=(indices,acute_group[indices],damage_plan,disruption_plan)
    pools={**aggs.by_hazard.aggregation_pools,**aggs.portfolio.aggregation_pools}
    def prepare(h,qt,gids):
        keys={}
        for g in np.unique(gids):
            key=K(quantity=qt,aggregation_id=ids[g],hazard_type=h)
            old=pools.get(key,np.array(0.))
            if np.ndim(old)==0: pools[key]=np.full(n_events,old,dtype=float)
            keys[int(g)]=key
        return keys
    hazard_keys={(h,qt):prepare(h,qt,gids) for h,(_,gids,_,_) in plans.items() for qt in qts[:2]}
    portfolio_keys={qt:prepare(None,qt,acute_group) for qt in qts}
    provider=ia.UncorrelatedEventSeverityProvider({h:len(v) for h,v in inputs.idx_in_all_acute_impacted_assets.items()})
    rng=np.random.default_rng(seed=111)
    def loc(keys,gids):
        return np.searchsorted(np.array(list(keys),dtype=np.int64),gids)
    hazard_loc={h:loc(hazard_keys[h,QT.DAMAGE],gids) for h,(_,gids,_,_) in plans.items()}
    portfolio_loc=loc(portfolio_keys[QT.DAMAGE],acute_group)
    def load_rows(keys,start,end):
        if not keys: return np.zeros((0,end-start))
        return np.stack([pools[key][start:end] for key in keys.values()])
    def store_rows(keys,start,end,rows):
        for i,key in enumerate(keys.values()): pools[key][start:end]=rows[i]
    chronic=np.asarray([[chronic_by_asset[a][j] for a in acute] for j in range(len(chron))],dtype=float).reshape(len(chron),len(acute))
    for start in range(0,n_events,event_batch_sz):
        end=min(start+event_batch_sz,n_events); size=end-start
        damage_total=np.zeros((len(acute),size)); rev_total=np.zeros_like(damage_total)
        # Maintain generator order and dtype exactly. Only batch-local totals survive the hazard loop.
        for h,inv in provider.next_inv_severities_in_batch(size,rng):
            idx,gids,dp,rp=plans[h]
            kd=hazard_keys[h,QT.DAMAGE]; kr=hazard_keys[h,QT.REVENUE_LOSS]
            hd=load_rows(kd,start,end); hr=load_rows(kr,start,end)
            u=1.0-inv
            timed("fused_hazard_kernel",hazard_kernel,u,idx,hazard_loc[h],tiv,revenue,dp,rp,damage_total,rev_total,hd,hr)
            store_rows(kd,start,end,hd); store_rows(kr,start,end,hr)
            COUNTS["hazard_event_pairs"]+=len(idx)*size
            COUNTS["hazard_kernel_calls"]+=1
        rows=[load_rows(portfolio_keys[qt],start,end) for qt in qts]
        timed("fused_cap_kernel",cap_kernel,portfolio_loc,tiv,revenue,chronic,damage_total,rev_total,*rows)
        for qt,row in zip(qts,rows): store_rows(portfolio_keys[qt],start,end,row)
        COUNTS["event_batches"]+=1
    return {k._replace(mitigated=False):v for k,v in pools.items()}

def run(impacts,fm,mode,events):
    STAGES.clear(); COUNTS.clear()
    with ExitStack() as stack:
        for name in ("_classify_impacts","_build_acute_structures","_build_chronic_arrays","_run_simulation","_summarise_results","_asset_level_drilldown"):
            fn=getattr(ia,name) if name!="_run_simulation" else {"baseline":BASE,"matrix":phase3.simulate,"fused":fused}[mode]
            stack.enter_context(patch.object(ia,name,functools.partial(timed,name,fn)))
        return ia.aggregate_impacts(impacts,fm,"ssp585",2050,n_events=events,event_batch_sz=256)

def main(a):
    if a.measure:
        # Report startup/JIT separately, and the actual process VmHWM including initialization.
        start=time.process_time()
        if a.measure=="fused": init_jit()
        init=time.process_time()-start
        impacts,fm=phase3.fixture(a.assets,a.case)
        cpu=time.process_time(); wall=time.perf_counter()
        results=run(impacts,fm,a.measure,a.events)
        print("MEASURE "+json.dumps(dict(cpu=time.process_time()-cpu,wall=time.perf_counter()-wall,
              rss_kib=phase3.hwm(),init_cpu=init,stages=dict(STAGES),counts=dict(COUNTS),keys=len(results))),flush=True)
        return
    # Fresh-process measurements first, before the parent compiles or allocates full fixtures.
    results=defaultdict(list)
    for mode in ("baseline","matrix","fused","fused","matrix","baseline","matrix","baseline","fused"):
        p=subprocess.run([sys.executable,__file__,"--assets",str(a.assets),"--case",a.case,"--events",str(a.events),"--measure",mode],capture_output=True,text=True)
        if p.returncode:
            print(p.stdout,p.stderr,flush=True);p.check_returncode()
        m=json.loads(next(l[8:] for l in p.stdout.splitlines() if l.startswith("MEASURE ")))
        results[mode].append(m)
        print("TRIAL "+json.dumps(dict(mode=mode,**m)),flush=True)
    impacts,fm=phase3.fixture(a.assets,a.case)
    x=run(impacts,fm,"baseline",a.events)
    y=run(impacts,fm,"fused",a.events)
    err=phase3.difference(x,y); counts=dict(COUNTS)
    assert counts["hazard_event_pairs"]>0 and counts.get("simulation_fallback",0)==0,counts
    med={k:{m:statistics.median(i[m] for i in v) for m in ("cpu","wall","rss_kib","init_cpu")} for k,v in results.items()}
    stages={k:{s:statistics.median(i["stages"].get(s,0) for i in v) for s in v[0]["stages"]} for k,v in results.items()}
    report=dict(case=a.case,assets=a.assets,events=a.events,error=err,counts=counts,median=med,stages=stages,runs=results,
      cpu_speedup=med["baseline"]["cpu"]/med["fused"]["cpu"],
      increment=med["matrix"]["cpu"]/med["fused"]["cpu"],
      rss_change_pct=100*(med["fused"]["rss_kib"]/med["baseline"]["rss_kib"]-1))
    print("RESULT "+json.dumps(report),flush=True)
    a.out.mkdir(parents=True,exist_ok=True)
    (a.out/f"{a.case}-{a.assets}.json").write_text(json.dumps(report,indent=2))

if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("--case",choices=("dense","sparse"),required=True)
    p.add_argument("--assets",type=int,required=True)
    p.add_argument("--events",type=int,default=4096)
    p.add_argument("--measure",choices=("baseline","matrix","fused"))
    p.add_argument("--out",type=Path,default=Path("evidence"))
    main(p.parse_args())
