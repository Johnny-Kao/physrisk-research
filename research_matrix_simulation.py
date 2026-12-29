"""Phase 3: array execution of the native #663 uncorrelated gross simulation."""
import argparse
from collections import defaultdict
from contextlib import contextmanager
import json
from pathlib import Path
import statistics
import subprocess
import sys
import time
from unittest.mock import patch
import numpy as np
sys.path.insert(0,str(Path.cwd()))
from physrisk.kernel import impact_aggregator as ia
from physrisk.kernel.assets import Asset
from physrisk.kernel.financial_model import DefaultFinancialModel, EqualDistributionFinancialDataProvider
from physrisk.kernel.hazards import Wind, RiverineInundation, ChronicHeat
from physrisk.kernel.impact import ImpactKey, AssetImpactResult
from physrisk.kernel.impact_distrib import ImpactDistrib, ImpactType
from physrisk.kernel.risk import QuantityType as QT, RiskQuantityKey as K
from physrisk.kernel.curve import ExceedanceCurve

BASE=ia._run_simulation
COUNTS=defaultdict(int)
BLOCK=256

def plan_curves(curves, attr):
    groups=defaultdict(list)
    fallback=[]
    for i,c in enumerate(curves):
        pair=getattr(c,attr)
        if pair is None: continue
        ec=pair[1]
        xp=1.0-ec.probs
        if len(xp)>1 and np.isfinite(xp).all() and np.isfinite(ec.values).all() and np.all(np.diff(xp)>0):
            groups[(xp.dtype.str,xp.tobytes())].append((i,xp,ec.values,ec.probs[0]))
        else:
            fallback.append((i,ec))
    plan=[]
    for items in groups.values():
        for start in range(0,len(items),BLOCK):
            block=items[start:start+BLOCK]
            plan.append((np.array([x[0] for x in block]),block[0][1],
                         np.stack([x[2] for x in block]),1.0-block[0][3]))
    return plan,fallback

def sample(plan, uniform, n):
    out=np.zeros((n,uniform.shape[1]))
    groups,fallback=plan
    for rows,xp,yp,threshold in groups:
        u=uniform[rows]
        # np.interp computes in float64. Preserve native zero-mass threshold.
        x=u.astype(np.float64)
        j=np.clip(np.searchsorted(xp,x,side="right")-1,0,len(xp)-2)
        y0=np.take_along_axis(yp,j,axis=1)
        y1=np.take_along_axis(yp,j+1,axis=1)
        y=y0+(y1-y0)/(xp[j+1]-xp[j])*(x-xp[j])
        y=np.where(x>=xp[-1],yp[:,-1,None],y)
        y=np.where(x<=xp[0],yp[:,0,None],y)
        out[rows]=np.where(u>threshold,y,0.)
        COUNTS["sampled_rows"]+=len(rows)
        COUNTS["matrix_sample_calls"]+=1
    for row,ec in fallback:
        out[row]=ec.get_samples(uniform[row])
        COUNTS["fallback_rows"]+=1
    return out

def simulate(inputs,financial_model,asset_tiv,asset_revenue,n_events=50000,event_batch_sz=1000,insurance_provider=None):
    # Native fallback for insurance, custom financial models and downtime models.
    # An explicit supported subset; never silently approximate nonlinear downtime.
    if (insurance_provider is not None or type(financial_model) is not DefaultFinancialModel
        or type(financial_model.data_provider) is not EqualDistributionFinancialDataProvider
        or financial_model.downtime_config.models):
        COUNTS["simulation_fallback"]+=1
        return BASE(inputs,financial_model,asset_tiv,asset_revenue,n_events,event_batch_sz,insurance_provider)
    COUNTS["simulation_matrix"]+=1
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
        indices=np.asarray(inputs.idx_in_all_acute_impacted_assets[h],dtype=int)
        plans[h]=(indices,acute_group[indices],plan_curves(curves,"damage"),plan_curves(curves,"disruption"))
    # Allocate event arrays only for touched keys. Preserve chronic scalar bags.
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
    # Indexing and curve packing paid once. Event slices retain the exact native RNG order.
    provider=ia.UncorrelatedEventSeverityProvider({h:len(v) for h,v in inputs.idx_in_all_acute_impacted_assets.items()})
    rng=np.random.default_rng(seed=111)
    def reduce_into(keys,gids,values,start,end):
        if not keys: return
        # Compact group rows so sparse active groups do not allocate inactive rows.
        gs=np.array(list(keys),dtype=int)
        loc=np.searchsorted(gs,gids)
        accum=np.stack([pools[keys[g]][start:end] for g in gs])
        np.add.at(accum,loc,values)
        for i,g in enumerate(gs):
            pools[keys[g]][start:end]=accum[i]
        COUNTS["matrix_reductions"]+=1
    chronic_rows=[np.array([chronic_by_asset[a][j] for a in acute]) for j in range(len(chron))]
    for start in range(0,n_events,event_batch_sz):
        end=min(start+event_batch_sz,n_events)
        size=end-start
        damage_total=np.zeros((len(acute),size))
        rev_total=np.zeros_like(damage_total)
        for h,inv in provider.next_inv_severities_in_batch(size,rng):
            idx,gids,damage_plan,disruption_plan=plans[h]
            u=1.0-inv
            damage=sample(damage_plan,u,len(idx))*tiv[idx,None]
            loss=sample(disruption_plan,u,len(idx))*revenue[idx,None]
            damage_total[idx]+=damage
            rev_total[idx]+=loss
            reduce_into(hazard_keys[h,QT.DAMAGE],gids,damage,start,end)
            reduce_into(hazard_keys[h,QT.REVENUE_LOSS],gids,loss,start,end)
        for row in chronic_rows: rev_total+=row[:,None]
        np.minimum(damage_total,tiv[:,None],out=damage_total)
        np.minimum(rev_total,revenue[:,None],out=rev_total)
        reduce_into(portfolio_keys[QT.DAMAGE],acute_group,damage_total,start,end)
        reduce_into(portfolio_keys[QT.REVENUE_LOSS],acute_group,rev_total,start,end)
        # Costs are zero under this native financial model, but retain the output keys
        # and apply the cap (including possible negative revenue).
        costs=np.minimum(np.zeros((len(acute),1)),revenue[:,None])
        reduce_into(portfolio_keys[QT.COSTS_INCREASE],acute_group,costs,start,end)
        COUNTS["event_batches"]+=1
    return {k._replace(mitigated=False):v for k,v in pools.items()}

def fixture(n,case):
    rng=np.random.default_rng(443)
    impacts={}
    for i in range(n):
        a=Asset(id=f"a{i:07}",latitude=0.,longitude=0.,aggregation_id=f"p{i%64:03}")
        acute=rng.random() < (0.01 if case=="sparse" else 0.50)
        scale=0.4+0.6*rng.random()
        for h in (Wind,RiverineInundation):
            active=acute and (h is Wind or i%3==0)
            # Different curves share probability grids; mixed damage/disruption,
            # duplicated probability knots exercise native fallback.
            p=np.array([.035,.01,.005]) if active else np.zeros(3)
            if active and i%17==0: p=np.array([.035,0.,.005])
            edges=np.array([0.,.2,.6,1.])*scale
            arr=[AssetImpactResult(ImpactDistrib(h,edges,p,"damage"))]
            if active and i%2==0:
                arr.append(AssetImpactResult(ImpactDistrib(h,edges*.6,p,"disruption",impact_type=ImpactType.disruption)))
            impacts[ImpactKey(a,h,"ssp585",2050)]=arr
        for sc,yr,p in (("ssp585",2050,.3),("historical",None,.4 if i%5==0 else .1)):
            impacts[ImpactKey(a,ChronicHeat,sc,yr)]=[AssetImpactResult(ImpactDistrib(
                ChronicHeat,np.array([0.,.2])*scale,np.array([p]),"heat",impact_type=ImpactType.disruption))]
    return impacts,DefaultFinancialModel(EqualDistributionFinancialDataProvider(),[])

def hwm():
    return next(int(l.split()[1]) for l in Path("/proc/self/status").read_text().splitlines() if l.startswith("VmHWM:"))

def run(impacts,fm,mode,events):
    COUNTS.clear()
    with patch.object(ia,"_run_simulation",simulate if mode=="matrix" else BASE):
        return ia.aggregate_impacts(impacts,fm,"ssp585",2050,n_events=events,event_batch_sz=256)

def difference(x,y):
    assert x.keys()==y.keys(),(len(x),len(y),list(x.keys()-y.keys())[:3],list(y.keys()-x.keys())[:3])
    error=0.
    for k,a in x.items():
        b=y[k]
        for u,v in ((a.values,b.values),(a.mean,b.mean),(a.semi_standard_deviation,b.semi_standard_deviation),
                    (a.exceedance_curve.values,b.exceedance_curve.values),(a.exceedance_curve.probs,b.exceedance_curve.probs)):
            if u is None or v is None: assert u is None and v is None; continue
            np.testing.assert_allclose(u,v,rtol=1e-12,atol=1e-13,err_msg=str(k))
            error=max(error,float(np.max(np.abs(np.asarray(u)-np.asarray(v)))))
    return error

def main(a):
    if a.measure:
        impacts,fm=fixture(a.assets,a.case)
        cpu=time.process_time(); wall=time.perf_counter()
        results=run(impacts,fm,a.measure,a.events)
        print("MEASURE "+json.dumps(dict(cpu=time.process_time()-cpu,wall=time.perf_counter()-wall,
             rss_kib=hwm(),counts=dict(COUNTS),keys=len(results))),flush=True)
        return
    impacts,fm=fixture(a.assets,a.case)
    x=run(impacts,fm,"baseline",a.events); y=run(impacts,fm,"matrix",a.events)
    err=difference(x,y); counts=dict(COUNTS)
    assert counts["sampled_rows"]>0 and counts["matrix_reductions"]>0 and counts["fallback_rows"]>0,counts
    print("DIFF "+json.dumps(dict(error=err,keys=len(x),counts=counts)),flush=True)
    del x,y,impacts,fm
    results=defaultdict(list)
    for mode in ("baseline","matrix","matrix","baseline","baseline","matrix"):
        p=subprocess.run([sys.executable,__file__,"--assets",str(a.assets),"--case",a.case,"--events",str(a.events),"--measure",mode],capture_output=True,text=True)
        if p.returncode:
            print(p.stdout,p.stderr,flush=True);p.check_returncode()
        m=json.loads(next(l[8:] for l in p.stdout.splitlines() if l.startswith("MEASURE ")))
        results[mode].append(m)
    med={k:{m:statistics.median(i[m] for i in v) for m in ("cpu","wall","rss_kib")} for k,v in results.items()}
    report=dict(case=a.case,assets=a.assets,events=a.events,error=err,counts=counts,median=med,runs=results,
      cpu_speedup=med["baseline"]["cpu"]/med["matrix"]["cpu"],
      wall_speedup=med["baseline"]["wall"]/med["matrix"]["wall"],
      rss_change_pct=100*(med["matrix"]["rss_kib"]/med["baseline"]["rss_kib"]-1))
    print("RESULT "+json.dumps(report),flush=True)
    a.out.mkdir(parents=True,exist_ok=True)
    (a.out/f"{a.case}-{a.assets}.json").write_text(json.dumps(report,indent=2))

if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("--case",choices=("dense","sparse"),required=True)
    p.add_argument("--assets",type=int,required=True)
    p.add_argument("--events",type=int,default=4096)
    p.add_argument("--measure",choices=("baseline","matrix"))
    p.add_argument("--out",type=Path,default=Path("evidence"))
    main(p.parse_args())
