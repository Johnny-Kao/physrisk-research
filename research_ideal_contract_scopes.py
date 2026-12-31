"""Research-only proof of semantic scope vs scheduling scope.
Native provider's actual temporal function is the oracle; source read boundary
is replaced with deterministic in-memory arrays. No production performance claim.
"""
import asyncio
import tempfile
from pathlib import Path
from types import SimpleNamespace
import numpy as np
from physrisk.data.hazard_data_provider import CascadingHazardDataProvider
from physrisk.data.scenario_year_resolution import ScenarioYear, WeightedSum
from physrisk.kernel.hazards import RiverineInundation

S0=ScenarioYear("ssp245",2030)
S1=ScenarioYear("ssp245",2050)
OUT=ScenarioYear("ssp245",2070)
RESOURCE=SimpleNamespace(units="m",path="test/{scenario}_{year}",
    path_for_scenario_year=lambda s,y:f"test/{s}_{y}")

class ArrayProvider(CascadingHazardDataProvider):
    def __init__(self,a,b):
        self.hazard_type=RiverineInundation
        self.inputs={S0:a,S1:b}
        self.calls=0
    async def get_single_item(self,source,latitudes,longitudes,buffer,concrete_path):
        self.calls+=1
        v=self.inputs[source][latitudes.astype(int)]
        return source,v,np.ones(len(v),dtype=bool),np.arange(v.shape[1]),"m"

async def native(a,b,weights,rows):
    p=ArrayProvider(a,b)
    rr=await p.get_scenarios_and_years(np.ones(len(rows),bool),rows,rows,
        "flood_depth",RESOURCE,{OUT:WeightedSum([(S0,weights[0]),(S1,weights[1])])},None)
    return rr[OUT].values

def plan(a,b,weights,tile):
    # Distinguish the exact semantic scope of native np.all() from execution tiles.
    # Provisional outputs use disk-backed storage purely as a feasibility choice.
    # No claim that disk is the preferred production backend or that this bounds
    # whole-process RSS. Source arrays stand in for tile-local reads.
    up=True; down=True; out_up=True; out_down=True
    visits=0
    with tempfile.TemporaryDirectory() as d:
        pending=np.memmap(Path(d)/"pending.bin",mode="w+",dtype=np.float64,shape=a.shape)
        for i in range(0,len(a),tile):
            x=a[i:i+tile]; y=b[i:i+tile]; z=x*weights[0]+y*weights[1]
            visits+=2
            up=up and bool(np.all(np.diff(x)>=0) and np.all(np.diff(y)>=0))
            down=down and bool(np.all(np.diff(x)<=0) and np.all(np.diff(y)<=0))
            out_up=out_up and bool(np.all(np.diff(z)>=0))
            out_down=out_down and bool(np.all(np.diff(z)<=0))
            pending[i:i+tile]=z
        extrap=a.shape[1]>1 and weights[0]*weights[1]<0
        # The global native gate is authoritative; only then can a tile's
        # result be finalized. Preserve native single-step correction exactly.
        if extrap and up and not out_up:
            for i in range(0,len(a),tile):
                z=pending[i:i+tile]
                z[:,1:] -= np.minimum(np.diff(z),0.)
        elif extrap and not up and down and not out_down:
            for i in range(0,len(a),tile):
                z=pending[i:i+tile]
                z[:,1:] -= np.maximum(np.diff(z),0.)
        result=np.array(pending)
        pending.flush()
        del pending
    return result,visits

async def main():
    a=np.array([[0.,3.,6.],[0.,3.,2.]])
    b=np.array([[0.,1.,4.],[0.,1.,4.]])
    w=(-1.,2.)
    full=await native(a,b,w,np.arange(2))
    split=np.concatenate([await native(a,b,w,np.array([i])) for i in range(2)])
    np.testing.assert_array_equal(full,np.array([[0.,-1.,2.],[0.,-1.,6.]]))
    np.testing.assert_array_equal(split,np.array([[0.,0.,2.],[0.,-1.,6.]]))
    print("NATIVE_SEMANTIC_SCOPE_COUNTEREXAMPLE",full.tolist(),split.tolist(),flush=True)
    aa=np.array([[0.,3.,6.],[2.,4.,7.],[1.,5.,9.]])
    bb=np.array([[0.,1.,4.],[2.,3.,5.],[1.,2.,8.]])
    cases=[("mixed",a,b,w),("up",aa,bb,w),("down",-aa,-bb,w),
           ("nan",np.vstack([aa,[0.,np.nan,5.]]),np.vstack([bb,[0.,2.,4.]]),w),
           ("interpolation",a,b,(.5,.5)),("constant",np.ones((3,3)),np.ones((3,3))*2,w),
           ("single_bin",aa[:,:1],bb[:,:1],w)]
    n=0
    for label,x,y,weights in cases:
        for perm in (np.arange(len(x)),np.arange(len(x))[::-1]):
            x0=x[perm];y0=y[perm]
            expected=await native(x0,y0,weights,np.arange(len(x0)))
            for tile in (1,2,16):
                got,visits=plan(x0,y0,weights,tile)
                np.testing.assert_array_equal(got,expected)
                n+=1
        print("BOUNDED_PARITY",label,flush=True)
    print(f"PASS {n} exact comparisons; synthetic source boundary; no RSS or I/O throughput claim",flush=True)

if __name__=="__main__":
    asyncio.run(main())
