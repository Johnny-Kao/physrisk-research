"""Research-only frozen request binding and scheduling. Explicit immutable-input
contract; not a generic cache over mutable user assets or arbitrary custom models."""
import argparse,inspect,json,logging,resource,time
from collections import Counter
from contextlib import ExitStack
from unittest.mock import patch
import numpy as np
import research_compiled_execution as c
b=c.b
from physrisk.kernel.assets import HasStandardOfProtection

class Binding(c.Memo):
    def __init__(self,selector):
        super().__init__(selector)
        self.bound={}
        self.snapshots={}
    def select(self,asset,hazard,indicator,impact):
        self.stats["binding_lookups"]+=1
        if type(asset) is not b.Asset:return super().select(asset,hazard,indicator,impact)
        k=(asset,hazard,indicator,impact)
        if k not in self.bound:
            self.snapshots.setdefault(asset,tuple(getattr(asset,a,None) for a in self.attrs))
            self.bound[k]=super().select(asset,hazard,indicator,impact)
            self.stats["resolved_bindings"]+=1
        else:self.stats["binding_hits"]+=1
        return self.bound[k]
    def assert_unchanged(self):
        # Diagnostic only, not protection against transient mutation. Requires explicit
        # owned immutable inputs and pure selectors/models throughout execution.
        assert all(tuple(getattr(a,x,None) for x in self.attrs)==v for a,v in self.snapshots.items())

def variant(schedule):
    src=inspect.getsource(c.compiled)
    old="        if len(data)==3:"
    assert src.count(old)==1
    src=src.replace(old,"        if isinstance(asset,HasStandardOfProtection):return None\n"+old)
    if schedule:
        old="                    else:\n                        flush();native(row)"
        assert src.count(old)==1
        src=src.replace(old,"                    else:\n                        if type(model) is not b.ConfigBasedVulnerabilityModelAcute or type(model.selector) is not b.ConfigBasedImpactFunctionSelector:flush()\n                        native(row)")
    ns=dict(c.compiled.__globals__);ns["HasStandardOfProtection"]=HasStandardOfProtection
    exec(compile(src,"<research-scheduler>","exec"),ns)
    return ns["compiled"]

bound_kernel=variant(False)
scheduled_kernel=variant(True)

def run(assets,selector,mode,chunk):
    # Explicit fixture ownership. Unknown custom models are outside this binding contract.
    h=b.SyntheticHazard();scenarios=["historical","ssp245","ssp585"];years=[2030,2050]
    if not mode.startswith(("bound_","scheduled_")): return c.execute(assets,selector,mode,chunk)
    bound={}
    with ExitStack() as stack:
        for candidates in selector.models.values():
            for model in candidates:
                if type(model) not in (b.ConfigBasedVulnerabilityModelAcute,b.ConfigBasedVulnerabilityModelParam):continue
                s=model.selector
                if type(s) is not b.ConfigBasedImpactFunctionSelector or id(s) in bound:continue
                memo=Binding(s);bound[id(s)]=memo
                stack.enter_context(patch.object(s,"select",memo.select))
        kernel=scheduled_kernel if mode.startswith("scheduled_") else bound_kernel
        out,stats=kernel(assets,h,selector,scenarios,years,mode.split("_",1)[1],chunk)
        for memo in bound.values():
            memo.assert_unchanged()
            stats.update(memo.stats)
    return out,stats,h.requests

def mutation_counterexample():
    assets,s=c.fixture(2)
    selector=next(iter(s.models.values()))[0].selector
    asset=assets[0];bound=Binding(selector)
    first=bound.select(asset,b.Wind,"max_speed",b.ImpactType.damage)
    asset.type="b"
    native=selector.select(asset,b.Wind,"max_speed",b.ImpactType.damage)
    assert first is not native
    assert bound.select(asset,b.Wind,"max_speed",b.ImpactType.damage) is first
    try:bound.assert_unchanged()
    except AssertionError:print("MUTATION_COUNTEREXAMPLE stale binding detected after mutation; no generic use",flush=True)
    else:raise AssertionError("mutation was not detected")

def verify(n,chunk,archetypes):
    mutation_counterexample()
    assets,s=c.fixture(n,archetypes)
    # A plain Asset can expose a dynamic SOP method via kwargs/attributes.
    # Explicitly exercise the type-only guard counterexample with native oracle.
    assets[0].get_protection_return_period=lambda hazard:20. if hazard is b.RiverineInundation else None
    assert isinstance(assets[0],HasStandardOfProtection)
    ref,_,req=run(assets,s,"details",chunk)
    for mode in ("bound_distribution","scheduled_distribution","bound_mean","scheduled_mean"):
        out,stats,r=run(assets,s,mode,chunk)
        assert list(ref)==list(out) and req==r
        counts=Counter();err=0.
        for k,rows in ref.items():
            assert len(rows)==len(out[k])
            for row,got in zip(rows,out[k]):
                want=row.impact
                if isinstance(want,b.EmptyImpactDistrib):
                    assert isinstance(got,b.EmptyImpactDistrib) and got.empty_reason==want.empty_reason
                    counts[want.empty_reason.name]+=1;continue
                if mode.endswith("mean"):
                    assert (want.hazard_type,want.hazard_indicator_id,want.impact_type,tuple(want.path))==(got.hazard_type,got.indicator,got.impact_type,got.path)
                    np.testing.assert_allclose(got.value,want.mean_impact(),rtol=1e-11,atol=2e-14)
                    err=max(err,abs(got.value-want.mean_impact()))
                else:
                    assert (want.hazard_type,want.hazard_indicator_id,want.impact_type,tuple(want.path))==(got.hazard_type,got.hazard_indicator_id,got.impact_type,tuple(got.path))
                    np.testing.assert_array_equal(got.impact_bin_edges,want.impact_bin_edges)
                    np.testing.assert_allclose(got.probabilities,want.probabilities,rtol=1e-11,atol=2e-14)
                counts["valid"]+=1
        assert stats["binding_hits"] and stats["prepared_rows"] and stats["batch_failed"]==0 and stats["max_pending"]<=chunk
        print("VERIFY "+json.dumps(dict(mode=mode,rows=dict(counts),max_mean_error=err,stats=dict(stats))),flush=True)

if __name__=="__main__":
    logging.disable(logging.CRITICAL)
    p=argparse.ArgumentParser();p.add_argument("--mode",default="verify");p.add_argument("--n",type=int,default=128);p.add_argument("--chunk",type=int,default=128);p.add_argument("--archetypes",choices=["shared","unique"],default="shared")
    a=p.parse_args()
    if a.mode=="verify":verify(a.n,a.chunk,a.archetypes)
    else:
        assets,s=c.fixture(a.n,a.archetypes);t=time.perf_counter();cpu=time.process_time()
        out,stats,r=run(assets,s,a.mode,a.chunk)
        print("MEASURE "+json.dumps(dict(mode=a.mode,n=a.n,archetypes=a.archetypes,wall=time.perf_counter()-t,cpu=time.process_time()-cpu,rss_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,requests=r,keys=len(out),stats=dict(stats))),flush=True)
