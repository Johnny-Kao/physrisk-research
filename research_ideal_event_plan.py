"""Research-only event plan. Native random stream, loss formulas, chronic setup,
stores, score and result consumers. Explicitly eligible immutable fixture only.
Group identical *curve parameters*, never share independently sampled events.
No new dependency/JIT or altered floating-point reduction order.
"""
from collections import Counter
from contextlib import contextmanager
import inspect
import time
import numpy as np
from physrisk.kernel import impact_aggregator as agg
from physrisk.kernel.curve import ExceedanceCurve
from physrisk.kernel.financial_model import DefaultFinancialModel
from physrisk.kernel.risk import QuantityType as QT, RiskQuantityKey
from physrisk.vulnerability_models.downtime import ConfigBasedDowntimeModel
from physrisk.vulnerability_models.config_based_impact_curves import ImpactCurveKey
from research_ideal_portfolio_integration import Financials, insurance

Q=(QT.DAMAGE,QT.REVENUE_LOSS,QT.COSTS_INCREASE)
NATIVE=agg._run_simulation
STATS=Counter()

class Unsupported(Exception): pass

def finite_nonnegative(a):
    a=np.asarray(a)
    if not np.all(np.isfinite(a)) or np.any(a<0): raise Unsupported("nonfinite or negative static parameters")

def key_array(a):
    a=np.asarray(a)
    return a.dtype.str,a.shape,a.tobytes()

class Curves:
    """Batch only exact identical curve parameters; every row uses its own draws."""
    def __init__(self,curves,exceedance):
        self.groups={}
        for i,c in enumerate(curves):
            if c is None: continue
            if exceedance:
                if type(c) is not ExceedanceCurve: raise Unsupported("custom exceedance curve")
                finite_nonnegative(c.probs);finite_nonnegative(c.values)
                if np.any(c.probs>1):raise Unsupported("probability")
                x=1.0-c.probs;y=c.values;threshold=1.0-c.probs[0]
            else:
                x=np.asarray(c.points_x);y=np.asarray(c.points_y);threshold=None
                finite_nonnegative(x);finite_nonnegative(y)
                if np.any(np.diff(x)<=0):raise Unsupported("downtime knots")
            k=(key_array(x),key_array(y),None if threshold is None else key_array(threshold))
            if k not in self.groups:self.groups[k]=[[],x,y,threshold]
            self.groups[k][0].append(i)
        self.groups=[(np.asarray(ii,dtype=np.intp),x,y,t) for ii,x,y,t in self.groups.values()]
    def evaluate(self,values):
        result=np.zeros(values.shape,dtype=np.float64)
        for ii,x,y,t in self.groups:
            v=values[ii]
            z=np.interp(v,x,y)
            if t is not None:z=np.where(v>t,z,0.0)
            result[ii]=z
        return result

class Routes:
    """Native ordered sum: first contribution copied, remaining added in order.
    No sorting of summands, no pairwise/grouped reduction or fastmath.
    """
    def __init__(self,assets):
        groups={};ids=[];first=[];rest=[]
        for i,a in enumerate(assets):
            g=a.aggregation_id
            if g not in groups:groups[g]=len(groups);first.append(i)
            else:rest.append(i)
            ids.append(groups[g])
        self.groups=list(groups)
        self.ids=np.asarray(ids,dtype=np.intp)
        self.first=np.asarray(first,dtype=np.intp)
        self.rest=np.asarray(rest,dtype=np.intp)
    def reduce(self,x):
        out=x[self.first].copy()
        if len(self.rest):np.add.at(out,self.ids[self.rest],x[self.rest])
        return out

class HazardPlan:
    def __init__(self,h,curves,indices,assets,tiv,rev,fin,ins,seen):
        self.h=h;self.ii=np.asarray(indices,dtype=np.intp)
        self.first=np.asarray([i for i in indices if i not in seen],dtype=np.intp)
        self.later=np.asarray([i for i in indices if i in seen],dtype=np.intp)
        self.first_local=np.asarray([j for j,i in enumerate(indices) if i not in seen],dtype=np.intp)
        self.later_local=np.asarray([j for j,i in enumerate(indices) if i in seen],dtype=np.intp)
        seen.update(indices)
        self.assets=[assets[i] for i in indices];self.routes=Routes(self.assets)
        self.tiv=tiv[self.ii,None];self.rev=rev[self.ii,None]
        self.damage=Curves([None if c.damage is None else c.damage[1] for c in curves],True)
        self.disruption=Curves([None if c.disruption is None else c.disruption[1] for c in curves],True)
        downtime=[]
        for a,c in zip(self.assets,curves):
            if c.damage is None:
                downtime.append(None);continue
            models=fin.downtime_config.downtime_model_for_asset_of_type(type(a))
            if not models or len(models)!=1:
                downtime.append(None);continue
            m=models[0]
            if type(m) is not ConfigBasedDowntimeModel:raise Unsupported("custom downtime")
            downtime.append(m.curves[ImpactCurveKey.get(a,m.asset_attributes,m.curves.keys())])
        self.downtime=Curves(downtime,False)
        self.ins=None
        if ins is not None:
            info=[[ins(a,h,q) for a in self.assets] for q in Q[:2]]
            for infos in info:
                for p in infos:
                    finite_nonnegative(p)
                    if p.uptake>1:raise Unsupported("insurance uptake")
            # Native NumPy 2 weak Python float comparison with float32 RNG array.
            self.ins=[]
            for infos,scale in zip(info,(self.tiv,self.rev)):
                threshold=np.array([1.0-x.uptake for x in infos],dtype=np.float32)[:,None]
                ded=scale*np.array([x.deductable for x in infos])[:,None]
                limit=scale*np.array([x.limit for x in infos])[:,None]
                self.ins.append((threshold,ded,limit))
        STATS["hazard_rows"]+=len(indices)
        STATS["damage_curve_groups"]+=len(self.damage.groups)
        STATS["disruption_curve_groups"]+=len(self.disruption.groups)
        STATS["downtime_curve_groups"]+=len(self.downtime.groups)

    def losses(self,inv,insurance_randoms):
        q=1.0-inv
        dfrac=self.damage.evaluate(q)
        damage=self.tiv*dfrac
        revenue=np.zeros_like(damage)
        revenue+=self.downtime.evaluate(dfrac)*self.rev
        revenue+=self.disruption.evaluate(q)*self.rev
        yield damage,revenue
        if self.ins is not None:
            draw=insurance_randoms[self.ii]
            def net(loss,params):
                threshold,ded,limit=params
                covered=draw>threshold
                return loss-np.minimum(np.maximum(covered*loss-ded,0),limit)
            yield net(damage,self.ins[0]),net(revenue,self.ins[1])

class PlanData:
    def __init__(self,inputs,fin,tiv,rev,ins):
        self.assets=inputs.all_acute_impacted_assets
        t=np.array([tiv[a] for a in self.assets]);r=np.array([rev[a] for a in self.assets])
        finite_nonnegative(t);finite_nonnegative(r)
        for v in inputs.chronic_impacts_sorted.values():
            if not np.all(np.isfinite(v)):raise Unsupported("nonfinite chronic")
        self.routes=Routes(self.assets)
        seen=set();self.hazards={}
        for h,ii in inputs.idx_in_all_acute_impacted_assets.items():
            self.hazards[h]=HazardPlan(h,inputs.impacts_exceed_curves_sorted[h],ii,self.assets,t,r,fin,ins,seen)
        assert len(seen)==len(self.assets)

class EventPlan:
    def __init__(self,data,all_aggs,acute_caps):
        self.data=data;self.aggs=all_aggs
        self.cap=np.asarray([[acute_caps[a,q] for a in data.assets] for q in Q],dtype=float)
        # Exactly native first-encounter insertion order, all zero contributions retained.
        # Native scalar chronic setup already registered portfolio_total contributions.
        for h,hp in data.hazards.items():
            for a in hp.assets:
                for qt in Q[:2]:
                    k=RiskQuantityKey(quantity=qt,hazard_type=h,aggregation_id=a.aggregation_id)
                    contrib=agg.ContributionKey(asset_id=a.id,quantity=qt,hazard_type=h)
                    for aa in all_aggs:
                        p=aa.portfolio_by_hazard
                        if k not in p.stores:p.stores[k]=p.store_factory()
                        p.aggregation_pool_contribs[k].add(contrib)
        self.hazard_keys={h:[(RiskQuantityKey(quantity=q,hazard_type=h,aggregation_id=g),i,j)
                        for i,g in enumerate(hp.routes.groups) for j,q in enumerate(Q[:2])]
                        for h,hp in data.hazards.items()}
        self.total_keys=[[(RiskQuantityKey(quantity=q,aggregation_id=g),i) for i,g in enumerate(data.routes.groups)] for q in Q]
    def fill_batch(self,n,severity_provider,generator,insurance_generator):
        na=len(self.data.assets)
        ins=insurance_generator.random(size=(na,n),dtype=np.float32) if len(self.aggs)>1 else None
        amounts=np.zeros((len(self.aggs),2,na,n),dtype=float)
        for h,inv in severity_provider.next_inv_severities_in_batch(n,generator):
            p=self.data.hazards[h]
            assert inv.shape[0]==len(p.ii)
            for j,(damage,revenue) in enumerate(p.losses(inv,ins)):
                vals=(damage,revenue)
                reduced=[p.routes.reduce(v) for v in vals]
                batch=self.aggs[j].portfolio_by_hazard.batch
                for key,i,k in self.hazard_keys[h]:batch[key]=reduced[k][i]
                for k,v in enumerate(vals):
                    amounts[j,k,p.first]=v[p.first_local]
                    amounts[j,k,p.later]+=v[p.later_local]
            STATS["event_hazard_rows"]+=len(p.ii)
        for j,aa in enumerate(self.aggs):
            for k in range(3):
                x=amounts[j,k] if k<2 else np.zeros((na,n))
                reduced=self.data.routes.reduce(np.minimum(x,self.cap[k,:,None]))
                for key,i in self.total_keys[k]:aa.portfolio_total.batch[key]=reduced[i]
        STATS["batches"]+=1

# Keep setup, RNG provider, chronological score updates, native TailStore / FullStore
# and summary exactly the pinned implementation. Replace only the event-batch inner block.
def lower():
    src=inspect.getsource(NATIVE)
    src=src.replace("def _run_simulation(","def _run_simulation(_research_data,",1)
    start=src.index("        # insurance model: for each asset in the batch")
    end=src.index("        events = slice(event_start, event_end)",start)
    src=src[:start]+"""        _plan.fill_batch(event_end-event_start,severity_provider,generator,insurance_generator)

"""+src[end:]
    marker="    for event_start in range(0, n_events, event_batch_sz):"
    assert src.count(marker)==1
    src=src.replace(marker,"    _plan=EventPlan(_research_data,all_aggs,acute_caps)\n"+marker)
    globals_=dict(vars(agg));globals_["EventPlan"]=EventPlan
    exec(compile(src,"<research-event-plan>","exec"),globals_)
    return globals_["_run_simulation"]

LOWERED=lower()
SIG=inspect.signature(NATIVE)
def planned(*args,**kwargs):
    b=SIG.bind(*args,**kwargs);b.apply_defaults()
    inputs,fin,tiv,rev,ins=(b.arguments[k] for k in ("inputs","financial_model","asset_tiv","asset_revenue","insurance_provider"))
    t=time.process_time()
    # Fixture-only purity authorization. Arbitrary callbacks, subclass, external
    # severity providers, and dynamically mutating data retain original execution.
    if type(fin) is not DefaultFinancialModel or type(fin.data_provider) is not Financials or ins not in (insurance,None) or b.arguments["n_events"]<=0 or b.arguments["event_batch_sz"]<=0:
        STATS["fallback"]+=1
        return NATIVE(*args,**kwargs)
    try:data=PlanData(inputs,fin,tiv,rev,ins)
    except Unsupported:
        STATS["fallback"]+=1
        return NATIVE(*args,**kwargs)
    STATS["prepared"]+=1;STATS["plan_cpu"]+=time.process_time()-t
    try:return LOWERED(data,*args,**kwargs)
    finally:STATS["simulation_cpu"]+=time.process_time()-t

@contextmanager
def enable():
    assert agg._run_simulation is NATIVE
    STATS.clear()
    agg._run_simulation=planned
    try:yield
    finally:agg._run_simulation=NATIVE
