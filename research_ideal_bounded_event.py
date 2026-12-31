"""Research-only tiled execution of the validated ordered event plan.
Same logical batch size and native float32 draws; no changes to output stores.
Only the fixture-authorized default independent severity path is supported.
"""
from contextlib import contextmanager
from copy import copy
import numpy as np
import research_ideal_event_plan as ep

def partition_curves(curves,global_indices,width,count):
    groups=[[] for _ in range(count)]
    # Each group partitioned once in stream order; no scanning all groups per tile.
    starts=np.searchsorted(global_indices,np.arange(count+1)*width)
    for ii,x,y,t in curves.groups:
        tiles=global_indices[ii]//width
        cuts=np.r_[0,np.flatnonzero(np.diff(tiles))+1,len(ii)]
        for a,b in zip(cuts[:-1],cuts[1:]):
            tile=int(tiles[a])
            groups[tile].append((ii[a:b]-starts[tile],x,y,t))
    out=[]
    for gs in groups:
        c=copy(curves);c.groups=gs;out.append(c)
    return out

class RouteSlice:
    def __init__(self,route,lo,hi):
        self.ids=route.ids[lo:hi]
        a,b=np.searchsorted(route.first,[lo,hi])
        first=route.first[a:b]-lo
        rest=np.ones(hi-lo,dtype=bool);rest[first]=False
        self.first=first;self.rest=np.flatnonzero(rest)
    def add(self,out,x):
        # First native contribution is a copy, not addition to zero.
        out[self.ids[self.first]]=x[self.first]
        if len(self.rest):np.add.at(out,self.ids[self.rest],x[self.rest])

def reserve_streams(generator,counts,n,width):
    # Bounded replay of the native sequential draws; avoid relying on undocumented
    # PCG64 half-word advance internals. One stream per hazard, not new seeds.
    assert type(generator.bit_generator) is np.random.PCG64
    streams=[]
    for count in counts:
        bit=np.random.PCG64(0);bit.state=generator.bit_generator.state
        streams.append(np.random.Generator(bit))
        for lo in range(0,count,width):
            generator.random((min(width,count-lo),n),dtype=np.float32)
    return streams

class TiledEventPlan(ep.EventPlan):
    width=512
    def __init__(self,data,all_aggs,acute_caps):
        super().__init__(data,all_aggs,acute_caps)
        w=self.width;na=len(data.assets);nt=(na+w-1)//w
        self.tiles=[(lo,min(lo+w,na),RouteSlice(data.routes,lo,min(lo+w,na)),[]) for lo in range(0,na,w)]
        for h,p in data.hazards.items():
            assert np.all(np.diff(p.ii)>0),"hazard incidence not in native asset order"
            ends=np.searchsorted(p.ii,np.arange(nt+1)*w)
            dc=partition_curves(p.damage,p.ii,w,nt)
            rc=partition_curves(p.disruption,p.ii,w,nt)
            tc=partition_curves(p.downtime,p.ii,w,nt)
            first_mask=np.zeros(len(p.ii),dtype=bool);first_mask[p.first_local]=True
            for k,(lo,hi,_,pairs) in enumerate(self.tiles):
                a,b=ends[k:k+2]
                if a==b:continue
                s=copy(p)
                s.ii=p.ii[a:b]-lo
                s.tiv=p.tiv[a:b];s.rev=p.rev[a:b]
                s.damage=dc[k];s.disruption=rc[k];s.downtime=tc[k]
                if p.ins is not None:s.ins=[tuple(x[a:b] for x in vals) for vals in p.ins]
                f=first_mask[a:b]
                s.first=s.ii[f];s.first_local=np.flatnonzero(f)
                s.later=s.ii[~f];s.later_local=np.flatnonzero(~f)
                pairs.append((h,s,RouteSlice(p.routes,a,b)))
        ep.STATS["tiles_prepared"]+=nt

    def fill_batch(self,n,severity_provider,generator,insurance_generator):
        assert type(severity_provider) is ep.agg.UncorrelatedEventSeverityProvider
        d=self.data;v=len(self.aggs);w=self.width
        assert list(severity_provider.n_severity_zones_by_hazard)==list(d.hazards)
        counts=[len(p.ii) for p in d.hazards.values()]
        assert counts==list(severity_provider.n_severity_zones_by_hazard.values())
        streams=dict(zip(d.hazards,reserve_streams(generator,counts,n,w)))
        # Permanent batch totals per requested portfolio group, not per asset.
        hz={h:np.empty((v,2,len(p.routes.groups),n)) for h,p in d.hazards.items()}
        total=np.empty((v,3,len(d.routes.groups),n))
        for lo,hi,routes,pairs in self.tiles:
            rows=hi-lo
            ins=insurance_generator.random((rows,n),dtype=np.float32) if v>1 else None
            amounts=np.zeros((v,2,rows,n),dtype=float)
            ep.STATS["max_amount_bytes"]=max(ep.STATS["max_amount_bytes"],amounts.nbytes)
            ep.STATS["max_tile_rows"]=max(ep.STATS["max_tile_rows"],rows)
            for h,p,route in pairs:
                inv=streams[h].random((len(p.ii),n),dtype=np.float32)
                for j,vals in enumerate(p.losses(inv,ins)):
                    for k,value in enumerate(vals):
                        route.add(hz[h][j,k],value)
                        amounts[j,k,p.first]=value[p.first_local]
                        amounts[j,k,p.later]+=value[p.later_local]
                ep.STATS["event_hazard_rows"]+=len(p.ii)
            for j in range(v):
                for k in range(3):
                    x=amounts[j,k] if k<2 else np.zeros((rows,n))
                    routes.add(total[j,k],np.minimum(x,self.cap[k,lo:hi,None]))
            ep.STATS["tile_batches"]+=1
        for j,aa in enumerate(self.aggs):
            for h,keys in self.hazard_keys.items():
                for key,i,k in keys:aa.portfolio_by_hazard.batch[key]=hz[h][j,k,i]
            for k,keys in enumerate(self.total_keys):
                for key,i in keys:aa.portfolio_total.batch[key]=total[j,k,i]
        ep.STATS["max_group_bytes"]=max(ep.STATS["max_group_bytes"],total.nbytes+sum(x.nbytes for x in hz.values()))
        ep.STATS["batches"]+=1
        if streams:
            assert list(streams.values())[-1].bit_generator.state==generator.bit_generator.state

@contextmanager
def enable(width=512):
    assert width>0
    class Configured(TiledEventPlan):pass
    Configured.width=width
    old_class,old_lower=ep.EventPlan,ep.LOWERED
    try:
        ep.EventPlan=Configured;ep.LOWERED=ep.lower()
        with ep.enable():yield
    finally:
        ep.EventPlan=old_class;ep.LOWERED=old_lower

def check_rng():
    for width in (1,3,17):
        for batch in (1,3,250,251):
            a=np.random.default_rng(111);b=np.random.default_rng(111)
            # Odd prefix creates a cached half-word in the native PCG64 stream.
            np.testing.assert_array_equal(a.random(3,dtype=np.float32),b.random(3,dtype=np.float32))
            for _ in range(3):
                counts=[7,13,2]
                expected=[a.random((c,batch),dtype=np.float32) for c in counts]
                streams=reserve_streams(b,counts,batch,width)
                for c,x,s in zip(counts,expected,streams):
                    chunks=[s.random((min(width,c-i),batch),dtype=np.float32) for i in range(0,c,width)]
                    np.testing.assert_array_equal(x,np.concatenate(chunks))
                assert a.bit_generator.state==b.bit_generator.state
                assert streams[-1].bit_generator.state==b.bit_generator.state
