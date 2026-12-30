"""Research: request-scoped curve binding and compatible-grid preprocessing.
No upstream patch. Explicit immutable config ownership in experiment; custom fallback."""
import argparse, copy, json, logging, resource, time
from collections import Counter, defaultdict
from contextlib import ExitStack
from unittest.mock import patch
import numpy as np
import research_typed_execution as b
from physrisk.vulnerability_models.config_based_vuln_model_acute import ureg
from physrisk.utils.units import needs_conversion

class Memo:
    def __init__(self, selector, limit=8192):
        self.native=selector.select
        self.attrs=tuple(sorted({"occupancy_code"}|{a for g in selector._groups.values() for a in g.asset_attributes}))
        self.cache={}
        self.limit=limit
        self.stats=Counter()
    def select(self, asset, hazard, indicator, impact):
        self.stats["select_calls"]+=1
        # Only plain Asset: no assumptions about dynamic custom attribute access.
        if type(asset) is not b.Asset:
            self.stats["uncacheable"]+=1
            return self.native(asset,hazard,indicator,impact)
        vals=tuple(getattr(asset,a,None) for a in self.attrs)
        if any(type(v) not in (str,int,float,bool,type(None)) or (type(v) is float and not np.isfinite(v)) for v in vals):
            self.stats["uncacheable"]+=1
            return self.native(asset,hazard,indicator,impact)
        # Type tags distinguish values such as True and 1. No identity-only cache.
        k=(hazard,indicator,impact,tuple((type(v),v) for v in vals))
        if k in self.cache:
            self.stats["hits"]+=1
            return self.cache[k]
        self.stats["matcher_calls"]+=1
        result=self.native(asset,hazard,indicator,impact)
        if len(self.cache)<self.limit: self.cache[k]=result
        return result

def fixture(n, archetypes="shared"):
    assets,selector=b.build(n)
    # Split selector instances for custom model: config is immutable and shared read-only,
    # but custom methods never invoke the scoped memoization wrapper.
    for candidates in selector.models.values():
        for model in candidates:
            if type(model) not in (b.ConfigBasedVulnerabilityModelAcute,b.ConfigBasedVulnerabilityModelParam):
                model.selector=copy.copy(model.selector)
    if archetypes=="unique":
        # Occupancy is always part of the selection signature even if no OED group;
        # no configured OED match, type fallback remains identical.
        for i,a in enumerate(assets): a.occupancy_code=2000+i
    return assets,selector

def attach(selector, stack):
    by_id={}
    for candidates in selector.models.values():
        for model in candidates:
            if type(model) not in (b.ConfigBasedVulnerabilityModelAcute,b.ConfigBasedVulnerabilityModelParam): continue
            s=model.selector
            if type(s) is not b.ConfigBasedImpactFunctionSelector: continue
            if id(s) not in by_id:
                memo=Memo(s); by_id[id(s)]=memo
                stack.enter_context(patch.object(s,"select",memo.select))
    return list(by_id.values())

def compiled(assets,hazard,selector,scenarios,years,mode,chunk):
    model_assets=defaultdict(list)
    for asset in assets:
        for model in selector.vuln_models_for(asset): model_assets[model].append(asset)
    requests,responses=b._download_data_consolidated(hazard,model_assets,scenarios,years)
    results={}; pending=[]; stats=Counter(); grid_cache={}; op_cache={}
    def native(row):
        slot,idx,model,asset,data=row[:5]
        try:
            v=model.get_impact(asset,data)
            slot[idx]=b.mean_result(v) if mode=="mean" else v
            stats["fallback"]+=1
        except Exception:
            slot[idx]=b.EmptyImpactDistrib(b.EmptyReason.EXCEPTION);stats["exception"]+=1
    def config(curve):
        k=id(curve)
        if k not in op_cache:
            if type(curve) is b.CDFBasedVulnerabilityFunction:
                g=curve.haz_indicator
                if len(g)<2 or not np.isfinite(g).all() or not np.all(np.diff(g)>0) or not np.isfinite(curve.cdf).all() or not np.isfinite(curve.impact).all():
                    return None
                op=np.diff(curve.cdf,axis=1)
                op_cache[k]=(curve,op,op@((curve.impact[:-1]+curve.impact[1:])*.5))
            elif type(curve) is b.PiecewiseLinearImpactCurve:
                if not np.isfinite(curve.points_x).all() or not np.isfinite(curve.points_y).all():return None
                op_cache[k]=(curve,None,None)
            else:return None
        return op_cache[k]
    def grid(future):
        rp=future.return_periods
        if type(rp) is not np.ndarray or rp.dtype!=np.float64 or rp.ndim!=1 or not len(rp):return None
        key=rp.tobytes()
        if key not in grid_cache:
            if not np.isfinite(rp).all() or np.any(rp<=0) or np.any(np.diff(rp)<0):return None
            p=1./rp
            if len(grid_cache)>=4096:return None
            grid_cache[key]=np.r_[p[:-1]-p[1:],p[-1]]
            stats["unique_return_grids"]+=1
        return key
    def candidate(model,asset,data):
        if type(model) is not b.ConfigBasedVulnerabilityModelAcute or type(asset) is not b.Asset or type(model.selector) is not b.ConfigBasedImpactFunctionSelector:return None
        if len(data)==3:
            if type(data[2]) is not b.HazardParameterDataResponse or data[2].parameter!=0.:return None
        elif len(data)!=1:return None
        future=data[0]
        if type(future) is not b.HazardEventDataResponse:return None
        curve=model.selector.select(asset,model.hazard_type,model.indicator_id,model.impact_type)
        if curve is None or config(curve) is None:return None
        key=grid(future);x=future.intensities
        if key is None or type(x) is not np.ndarray or x.dtype!=np.float64 or x.ndim!=1 or len(x)!=len(future.return_periods):return None
        # Restrict conversion to known positive affine unit pair in this prototype.
        convert=needs_conversion(future.units,curve.indicator_units)
        if convert and (future.units,curve.indicator_units)!=("km/h","m/s"):return None
        return curve,key,convert,future.units
    def render(row,bins,q,value):
        slot,idx,model,asset,data=row[:5]
        path=tuple(d.path for d in data)
        if mode=="mean": return b.Mean(model.hazard_type,model.indicator_id,model.impact_type,path,float(value))
        return b.ImpactDistrib(model.hazard_type,bins,q,hazard_indicator_id=model.indicator_id,impact_type=model.impact_type,path=list(path))
    def flush():
        if not pending:return
        stats["max_pending"]=max(stats["max_pending"],len(pending))
        groups=defaultdict(list)
        for row in pending:
            curve,key,convert,unit=row[5]
            groups[id(curve),key,convert,unit].append(row)
        for rows in groups.values():
            curve,key,convert,_=rows[0][5]
            # No partial publication if vectorized execution fails; replay native rows.
            try:
                x=np.stack([r[4][0].intensities for r in rows])
                valid=np.isfinite(x).all(axis=1)&np.all(np.diff(x,axis=1)>=0,axis=1)
                good=[row for row,ok in zip(rows,valid) if ok]
                bad=[row for row,ok in zip(rows,valid) if not ok]
                if not good:
                    for row in bad:native(row)
                    continue
                x=x[valid]
                if convert:
                    x=ureg.convert(x,rows[0][4][0].units,curve.indicator_units)
                    stats["conversion_batches"]+=1
                if not np.isfinite(x).all() or not np.all(np.diff(x,axis=1)>=0):raise ValueError("nonfinite/nonmonotone conversion")
                e=np.concatenate((x,x[:,-1:]),axis=1)
                p=np.broadcast_to(grid_cache[key],x.shape)
                _,op,mean_op=config(curve)
                outputs=[]
                if type(curve) is b.CDFBasedVulnerabilityFunction:
                    w=b.weights(curve,e,p)
                    if mode=="mean": vals=w@mean_op
                    else:q=w@op
                    for j,row in enumerate(good):
                        outputs.append(render(row,curve.impact,None if mode=="mean" else q[j],vals[j] if mode=="mean" else None))
                    stats["cdf"]+=len(good)
                    stats["conditional_cells_avoided"]+=len(good)*p.shape[1]*op.shape[1]
                else:
                    bins=curve.get_impact(e.copy())
                    if mode=="mean":vals=np.sum((bins[:,:-1]+bins[:,1:])*p/2,axis=1)
                    for j,row in enumerate(good):
                        outputs.append(render(row,bins[j],p[j],vals[j] if mode=="mean" else None))
                    stats["deterministic"]+=len(good)
                    stats["conditional_cells_avoided"]+=len(good)*p.shape[1]**2
                for row,v in zip(good,outputs):row[0][row[1]]=v
                stats["prepared_rows"]+=len(good);stats["preprocess_batches"]+=1
                for row in bad:native(row)
            except Exception:
                stats["batch_failed"]+=1
                for row in rows:native(row)
        pending.clear()
    for scenario in scenarios:
        for year in [-1] if scenario=="historical" else years:
            req=requests[b.ScenarioYear(scenario,year)]
            for model,aa in model_assets.items():
                for asset in aa:
                    data=[responses[r] for r in b.get_iterable(req[model,asset])]
                    k=b.ImpactKey(asset,model.hazard_type,scenario,None if year==-1 else year)
                    slot=results.setdefault(k,[]);idx=len(slot);slot.append(None)
                    row=(slot,idx,model,asset,data)
                    if any(isinstance(d,b.HazardDataFailedResponse) for d in data):
                        slot[idx]=b.EmptyImpactDistrib(b.EmptyReason.NO_DATA);stats["missing"]+=1;continue
                    try: c=candidate(model,asset,data)
                    except Exception:c=None
                    if c is not None:
                        pending.append((*row,c))
                        if len(pending)>=chunk:flush()
                    else:
                        flush();native(row)
                flush()
    assert all(v is not None for vs in results.values() for v in vs)
    return results,stats

def execute(assets,selector,mode,chunk):
    hazard=b.SyntheticHazard(); scenarios=["historical","ssp245","ssp585"];years=[2030,2050]
    with ExitStack() as stack:
        memos=attach(selector,stack) if mode.startswith(("memo_","compiled_")) else []
        if mode.startswith("compiled_"):
            out,stats=compiled(assets,hazard,selector,scenarios,years,mode.removeprefix("compiled_"),chunk)
        else:
            out,stats=b.execute(assets,hazard,selector,scenarios,years,mode.removeprefix("memo_"),chunk)
        for memo in memos:stats.update(memo.stats)
    return out,stats,hazard.requests

def verify_cache():
    # Actual matching: type/location, OED priority, unknown, mutation, missing, unique.
    def item(identifier,y):
        return b.VulnerabilityConfigItem(hazard_class="Wind",asset_class="Asset",asset_identifier=identifier,
             indicator_id="max_speed",indicator_units="m/s",points_x=[0.,100.],points_y=[0.,y])
    sel=b.ConfigBasedImpactFunctionSelector([item("type=a",.2),item("type=b",.4),item("occupancy_code=1051",.7)])
    memo=Memo(sel,limit=32)
    a=b.Asset(latitude=0.,longitude=0.,type="a")
    results=[]
    for typ,occ in [("a",None),("b",None),("a",1051),("b",1051),("b",1000),("z",1000),("a",1052),("a",None),("a",1051)]:
        a.type=typ;a.occupancy_code=occ
        want=sel.select(a,b.Wind,"max_speed",b.ImpactType.damage)
        got=memo.select(a,b.Wind,"max_speed",b.ImpactType.damage)
        assert got is want
        results.append(None if got is None else float(got.points_y[-1]))
    assert results==[.2,.4,.7,.7,.4,None,.2,.2,.7],results
    print("CACHE_MUTATION "+json.dumps(dict(results=results,stats=dict(memo.stats))),flush=True)

def verify(n,chunk,archetypes):
    verify_cache()
    assets,selector=fixture(n,archetypes)
    ref,_,req=execute(assets,selector,"details",chunk)
    modes=["memo_distribution","compiled_distribution","memo_mean","compiled_mean"]
    for mode in modes:
        out,stats,r=execute(assets,selector,mode,chunk)
        assert list(ref)==list(out) and req==r
        count=Counter();err=0.
        for k in ref:
            assert len(ref[k])==len(out[k])
            for row,got in zip(ref[k],out[k]):
                want=row.impact
                if isinstance(want,b.EmptyImpactDistrib):
                    assert isinstance(got,b.EmptyImpactDistrib) and got.empty_reason==want.empty_reason
                    count[want.empty_reason.name]+=1;continue
                if mode.endswith("mean"):
                    assert (want.hazard_type,want.hazard_indicator_id,want.impact_type,tuple(want.path))==(got.hazard_type,got.indicator,got.impact_type,got.path)
                    np.testing.assert_allclose(got.value,want.mean_impact(),rtol=1e-11,atol=2e-14)
                    err=max(err,abs(got.value-want.mean_impact()))
                else:
                    assert (want.hazard_type,want.hazard_indicator_id,want.impact_type,tuple(want.path))==(got.hazard_type,got.hazard_indicator_id,got.impact_type,tuple(got.path))
                    np.testing.assert_array_equal(got.impact_bin_edges,want.impact_bin_edges)
                    np.testing.assert_allclose(got.probabilities,want.probabilities,rtol=1e-11,atol=2e-14)
                count["valid"]+=1
        assert stats["hits"]>0 and stats["matcher_calls"]>0 and stats["max_pending"]<=chunk
        if mode.startswith("compiled"):assert stats["prepared_rows"] and stats["conversion_batches"] and stats["unique_return_grids"] and stats["fallback"] and stats["batch_failed"]==0,stats
        print("VERIFY "+json.dumps(dict(mode=mode,archetypes=archetypes,rows=dict(count),max_mean_error=err,stats=dict(stats))),flush=True)

if __name__=="__main__":
    logging.disable(logging.CRITICAL)
    p=argparse.ArgumentParser();p.add_argument("--mode",default="verify");p.add_argument("--n",type=int,default=128);p.add_argument("--chunk",type=int,default=128);p.add_argument("--archetypes",choices=["shared","unique"],default="shared")
    a=p.parse_args()
    if a.mode=="verify":verify(a.n,a.chunk,a.archetypes)
    else:
        assets,s=fixture(a.n,a.archetypes);t=time.perf_counter();cpu=time.process_time()
        out,stats,r=execute(assets,s,a.mode,a.chunk)
        print("MEASURE "+json.dumps(dict(mode=a.mode,n=a.n,archetypes=a.archetypes,wall=time.perf_counter()-t,cpu=time.process_time()-cpu,rss_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,requests=r,keys=len(out),stats=dict(stats))),flush=True)
