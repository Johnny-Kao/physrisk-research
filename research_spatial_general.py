"""Phase 4 research: general spatial execution with explicit geometry scope.

Two execution policies over the same logical requests:
- union: native single coordinate selection per concrete array;
- tiled: read each touched spatial chunk tile once, reduce floor areas online.
Native floor/interior nonfloor point selection is retained. Floor geometry
sampling uses inverse affine with CRS transform, regional clipping, and
explicit split geometry for periodic rasters. No arbitrary nonfloor area or
unsplit antimeridian policy is implied.
"""
import asyncio
from collections import defaultdict
from dataclasses import dataclass
from functools import lru_cache
import hashlib
import json
import math
import random
import resource as unix_resource
import statistics
import subprocess
import sys
import time
import warnings

import numpy as np
import shapely
from shapely import affinity
from shapely.geometry import Point, box, MultiPolygon
from shapely.ops import transform as geom_transform
from affine import Affine
from pyproj import CRS, Transformer
import zarr

from research_spatial_sampling import Spec, CountingStore, chunks
from research_spatial_provider import ResearchModel, Selector, resource, req, signature, event, verify
from research_spatial_sparse import SparseModel
from physrisk.data.scenario_year_resolution import resolve_exact_year
from physrisk.data.zarr_reader import ZarrReader
from tests.data.test_hazard_model_store import create_test_array

class UnsupportedSampling(ValueError):
    """Explicit research boundary; do not silently invent scientific semantics."""

@lru_cache(maxsize=32)
def is_wgs84(crs):
    return CRS.from_user_input(crs)==CRS.from_epsg(4326)

@lru_cache(maxsize=32)
def transformer(source,target):
    return Transformer.from_crs(source,target,always_xy=True)

def periodic_x(z,transform,crs):
    return (is_wgs84(crs)
            and abs(transform.b)<1e-12 and abs(transform.d)<1e-12
            and math.isclose(abs(transform.a)*z.shape[2],360.,rel_tol=0,abs_tol=1e-6))

def pixel_geometries(z,g):
    transform,crs=ZarrReader._get_spatial_metadata(z)
    inv=~transform
    # Shapely expects [a,b,d,e,xoff,yoff], not the transposed
    # affine coefficients used by the existing shape reader.
    matrix=[inv.a,inv.b,inv.d,inv.e,inv.c,inv.f]
    if g.is_empty:
        return []
    if not g.is_valid:
        raise UnsupportedSampling("invalid geometry")
    if not is_wgs84(crs):
        g=geom_transform(transformer("EPSG:4326",crs).transform,g)
    if periodic_x(z,transform,crs):
        parts=list(g.geoms) if g.geom_type=="MultiPolygon" else [g]
        xmin,xmax=sorted([transform.c,(transform*(z.shape[2],0))[0]])
        shifted=[]
        for part in parts:
            if part.bounds[2]-part.bounds[0]>180:
                raise UnsupportedSampling("ambiguous unsplit antimeridian geometry")
            lo=math.ceil((xmin-part.bounds[2])/360)
            hi=math.floor((xmax-part.bounds[0])/360)
            shifted.extend(affinity.translate(part,xoff=360*k) for k in range(lo,hi+1))
        parts=shifted
    else:
        parts=[g]
    return [affinity.affine_transform(part,matrix) for part in parts]

@dataclass
class AreaPlan:
    # Pixel geometries and candidate spatial tiles. Do not create one full
    # bounding-box mesh or one full coordinate vector for a large shape.
    geoms: list
    tiles: dict
    fallback: tuple|None=None

def tile_box(z,tile):
    cy,cx=z.chunks[1:]
    ty,tx=tile
    y0,x0=ty*cy,tx*cx
    return y0,min(y0+cy,z.shape[1]),x0,min(x0+cx,z.shape[2])

def cells_in_tile(z,area,tile):
    y0,y1,x0,x1=tile_box(z,tile)
    if area.fallback is not None:
        x,y=area.fallback
        if x0<=x<x1 and y0<=y<y1:
            return np.asarray([x]),np.asarray([y])
        return np.empty(0,dtype=int),np.empty(0,dtype=int)
    xx,yy=np.meshgrid(np.arange(x0,x1),np.arange(y0,y1))
    mask=np.zeros(xx.shape,dtype=bool)
    for g in area.tiles[tile]:
        mask|=shapely.intersects_xy(g,xx,yy)
    return xx[mask],yy[mask]

def compile_area(z,geometry):
    geoms=pixel_geometries(z,geometry)
    cy,cx=z.chunks[1:]
    tiles=defaultdict(list)
    for g in geoms:
        if not np.all(np.isfinite(g.bounds)):
            raise UnsupportedSampling("nonfinite projected geometry")
        if g.is_empty:
            continue
        x0,y0,x1,y1=g.bounds
        xl,xh=max(0,math.ceil(x0)),min(z.shape[2]-1,math.floor(x1))
        yl,yh=max(0,math.ceil(y0)),min(z.shape[1]-1,math.floor(y1))
        if xl<=xh and yl<=yh:
            for ty in range(yl//cy,yh//cy+1):
                for tx in range(xl//cx,xh//cx+1):
                    tiles[ty,tx].append(g)
    area=AreaPlan(geoms,dict(tiles))
    # Detect the no-grid-node case before any I/O so a tiny shape's legacy
    # bbox-centre fallback cannot reread a previously fetched chunk.
    if not any(cells_in_tile(z,area,t)[0].size for t in area.tiles):
        for g in geoms:
            if not g.intersects(box(0,0,z.shape[2],z.shape[1])):
                continue
            x0,y0,x1,y1=g.bounds
            x,y=int(math.floor((x0+x1)/2)),int(math.floor((y0+y1)/2))
            if 0<=x<z.shape[2] and 0<=y<z.shape[1]:
                area.fallback=(x,y)
                area.tiles={(y//cy,x//cx):[g]}
                return area
        area.tiles={}
    return area

@dataclass
class PointPlan:
    image: np.ndarray
    bounds: np.ndarray
    selection: tuple
    mode: str

def compile_points(reader,z,specs,n):
    # Keep upstream's vectorized CRS transformation, not one transformer per
    # request. Split only after selection so separate logical reducers survive.
    by_mode=defaultdict(list)
    for i,s in enumerate(specs):
        if s.is_point:
            by_mode[s.interpolation].append((i,s))
    plans={}
    for mode,group in by_mode.items():
        im,bounds,sel=reader._curves_selection(z,n,np.asarray([s.point.x for _,s in group]),
                                               np.asarray([s.point.y for _,s in group]),mode)
        pos=0
        periodic=periodic_x(z,*reader._get_spatial_metadata(z))
        for (i,s),inside in zip(group,bounds):
            if inside:
                image=im[:,pos:pos+1]
                sub=tuple(v[pos*n:(pos+1)*n] if mode=="floor" else v[pos:pos+1] for v in sel)
                pos+=1
                if mode!="floor":
                    x,y=image[0,0],image[1,0]
                    if not (0<=y<z.shape[1]-1 and (periodic or 0<=x<z.shape[2]-1)):
                        raise UnsupportedSampling("nonfloor point at raster boundary")
            else:
                image=im[:,:0]
                sub=tuple(v[:0] for v in sel)
            if any(np.any(v<0) or np.any(v>=z.shape[k]) for k,v in enumerate(sub)):
                raise UnsupportedSampling("point selection outside raster")
            plans[i]=PointPlan(image,np.asarray([inside]),sub,mode)
    return plans

def reduce_area(data,n):
    if not np.size(data):
        return np.full(n,np.nan)
    return np.fmax.reduce(ZarrReader._handle_legacy_nans(data).reshape(-1,n),axis=0)

def area_selection(z,area,n):
    xy_cells=[cells_in_tile(z,area,t) for t in sorted(area.tiles)]
    if not xy_cells:
        return tuple(np.empty(0,dtype=int) for _ in range(3))
    xs=np.concatenate([p[0] for p in xy_cells])
    ys=np.concatenate([p[1] for p in xy_cells])
    return ZarrReader._floor_selection(z.shape,np.vstack([xs,ys]),n)

async def union_execute(reader,z,plans,n,metrics):
    selections=[p.selection if isinstance(p,PointPlan) else area_selection(z,p,n) for p in plans]
    encoded=[np.ravel_multi_index(tuple(v.reshape(-1) for v in sel),z.shape) for sel in selections]
    logical=np.concatenate(encoded) if encoded else np.empty(0,dtype=np.int64)
    unique,inverse=np.unique(logical,return_inverse=True)
    raw=await z.get_coordinate_selection(np.unravel_index(unique,z.shape)) if unique.size else np.empty(0)
    reconstructed=raw[inverse]
    results=[]
    start=0
    for p,sel,code in zip(plans,selections,encoded):
        stop=start+len(code)
        data=reconstructed[start:stop].reshape(sel[0].shape)
        if isinstance(p,PointPlan):
            results.append(reader._curves_from_data(data,p.image,p.bounds,n,p.mode)[0])
        else:
            results.append(reduce_area(data,n))
        start=stop
    metrics.update(selection_calls=int(bool(unique.size)),max_raw_read_bytes=raw.nbytes)
    return results,len(logical),len(unique)

async def tile_execute(reader,z,plans,n,metrics):
    # Key property: one native tile read per touched physical spatial tile.
    # Point dependencies are small and reconstructed after the tiles; each
    # floor-area reducer retains only n maxima while streaming data.
    cy,cx=z.chunks[1:]
    area_ops=defaultdict(list)
    point_ops=defaultdict(list)
    point_raw={}
    results={}
    for i,p in enumerate(plans):
        if isinstance(p,PointPlan):
            flat=tuple(v.reshape(-1) for v in p.selection)
            point_raw[i]=np.empty(len(flat[0]),dtype=z.dtype)
            for pos,(b,y,x) in enumerate(zip(*flat)):
                point_ops[int(y)//cy,int(x)//cx].append((i,pos,int(b),int(y),int(x)))
        else:
            results[i]=np.full(n,np.nan)
            for tile in p.tiles:
                area_ops[tile].append(i)
    logical=unique=0
    maxraw=calls=0
    for tile in sorted(set(area_ops)|set(point_ops)):
        y0,y1,x0,x1=tile_box(z,tile)
        # Gather only area nodes actually within geometry before reading.
        areas=[]
        for i in area_ops[tile]:
            xs,ys=cells_in_tile(z,plans[i],tile)
            if xs.size:
                areas.append((i,xs-x0,ys-y0))
        pts=point_ops[tile]
        if not areas and not pts:
            continue
        raw=np.asarray(await z.getitem((slice(None),slice(y0,y1),slice(x0,x1))))
        calls+=1
        maxraw=max(maxraw,raw.nbytes)
        touched=np.zeros(raw.shape,dtype=bool)
        for i,xs,ys in areas:
            vals=reader._handle_legacy_nans(raw[:,ys,xs])
            results[i]=np.fmax(results[i],np.fmax.reduce(vals,axis=1))
            touched[:,ys,xs]=True
            logical+=n*len(xs)
        for i,pos,b,y,x in pts:
            point_raw[i][pos]=raw[b,y-y0,x-x0]
            touched[b,y-y0,x-x0]=True
            logical+=1
        unique+=int(np.count_nonzero(touched))
    for i,p in enumerate(plans):
        if isinstance(p,PointPlan):
            data=point_raw[i].reshape(p.selection[0].shape)
            results[i]=reader._curves_from_data(data,p.image,p.bounds,n,p.mode)[0]
    metrics.update(selection_calls=calls,max_raw_read_bytes=maxraw)
    return [results[i] for i in range(len(plans))],logical,unique

async def general_plan(reader,path,specs,*,with_metadata=False,execution="union",metrics=None):
    z=await reader._get_array(path)
    indices,_=reader.get_index_values(z)
    n=len(indices)
    if len(z.shape)!=3 or n!=z.shape[0]:
        raise UnsupportedSampling("expected index,y,x raster with matching index metadata")
    plans=[]
    bounds=[]
    point_plans=compile_points(reader,z,specs,n)
    for i,s in enumerate(specs):
        if s.is_point:
            p=point_plans[i]
            bounds.append(bool(p.bounds[0]))
        else:
            if s.interpolation!="floor":
                raise UnsupportedSampling("nonfloor area policy not established")
            p=compile_area(z,s.shape())
            # Coverage ownership is still managed by provider policy.
            bounds.append(True)
        plans.append(p)
    metrics={} if metrics is None else metrics
    executor=union_execute if execution=="union" else tile_execute
    vals,logical,unique=await executor(reader,z,plans,n,metrics)
    results={s.name:v for s,v in zip(specs,vals)}
    if with_metadata:
        return results,logical,unique,np.asarray(indices),z.attrs.get("units","default"),np.asarray(bounds)
    return results,logical,unique

async def tiled_plan(reader,path,specs,*,with_metadata=False):
    return await general_plan(reader,path,specs,with_metadata=with_metadata,execution="tiled")

def write_array(root,path,shape,ch,transform,crs,units="m",values=None):
    z=create_test_array(root,path,shape=shape,chunks=ch)
    z.attrs.update({"transform_mat3x3":list(transform),"index_values":[float(10*(i+1)) for i in range(shape[0])],
                    "crs":crs,"units":units})
    if values is None:
        y,x=np.indices(shape[1:])
        z[:]=np.stack([(i*100000+y*1000+x).astype(np.float32) for i in range(shape[0])])
    else:
        z[:]=values
    return z

def make_store(entries):
    store=CountingStore()
    root=zarr.open_group(store=store,mode="w",zarr_format=2)
    for args in entries:
        write_array(root,*args)
    store.chunk_gets.clear()
    return store

def world_point(transform,crs,x,y):
    wx,wy=transform*(x,y)
    lon,lat=transformer(crs,"EPSG:4326").transform(wx,wy)
    return Point(lon,lat)

def world_geometry(transform,crs,shape):
    geom=affinity.affine_transform(shape,[transform.a,transform.b,transform.d,transform.e,transform.c,transform.f])
    return geom_transform(transformer(crs,"EPSG:4326").transform,geom)

def run_direct(entries,specs,execution):
    store=make_store(entries)
    reader=ZarrReader(store=store)
    m={}
    v,logical,unique,indices,units,bounds=reader._sync(general_plan(reader,entries[0][0],specs,
                                            execution=execution,with_metadata=True,metrics=m))
    return np.array([v[s.name] for s in specs]),dict(chunks(store),logical=logical,unique=unique,**m),indices,units,bounds

def expected_band(n,v):
    return np.array([i*100000+v for i in range(n)],dtype=float)

def grid_cases():
    cases=[
        ("regional_wgs84",(1,37,53),(1,8,11),Affine(.01,0,-10,0,-.01,45),"EPSG:4326"),
        ("web_mercator",(3,53,79),(2,13,17),Affine(100,0,1200000,0,-100,5800000),"EPSG:3857"),
        ("europe_rotated",(5,47,61),(2,9,12),Affine(250,20,4321000,10,-250,3210000),"EPSG:3035"),
        ("utm",(2,67,83),(1,16,13),Affine(30,0,500000,0,-30,5100000),"EPSG:32632"),
    ]
    for label,shape,ch,tr,crs in cases:
        n=shape[0]
        p=world_point(tr,crs,10.5,10.5)
        q=world_point(tr,crs,10.75,10.75)
        g=world_geometry(tr,crs,box(8.25,9.25,12.75,11.75))
        h=world_geometry(tr,crs,box(9.25,8.25,11.75,12.75))
        tiny=world_geometry(tr,crs,box(15.2,15.2,15.4,15.4))
        specs=[Spec("point",p),Spec("linear",q,interpolation="linear"),
               Spec("max",q,interpolation="max"),Spec("min",q,interpolation="min"),
               Spec("h",p,geometry=g),Spec("v",p,geometry=h),
               Spec("tiny",world_point(tr,crs,15.3,15.3),geometry=tiny)]
        expected=np.asarray([expected_band(n,v) for v in [10010,10260.25,11011,10010,11012,12011,15015]])
        ent=[("grid",shape,ch,tr,crs)]
        if label=="europe_rotated":
            legacy=ZarrReader(store=make_store(ent))
            try:
                old,_,_=legacy.get_max_curves("grid",[g,h,tiny],"floor")
            except Exception as e:
                print("NATIVE_ROTATED_GEOMETRY_COUNTEREXAMPLE",type(e).__name__,str(e))
            else:
                assert not np.allclose(old,expected[4:],rtol=0,atol=.02),(old,expected[4:])
                print("NATIVE_ROTATED_GEOMETRY_COUNTEREXAMPLE",json.dumps(old.tolist()))
        for mode in ["union","tiled"]:
            got,m,indices,units,bounds=run_direct(ent,specs,mode)
            assert np.allclose(got,expected,rtol=0,atol=0.02),(label,mode,got.tolist(),expected.tolist())
            assert units=="m" and np.all(bounds) and list(indices)==[10*(i+1) for i in range(n)]
            print("GRID_PASS",label,mode,json.dumps(m))
    # Check NaN normalization and clipped regional geometry, no periodic wrap.
    shape=(3,37,53)
    tr=Affine(.01,0,-10,0,-.01,45)
    v=np.ones(shape,dtype=np.float32)
    v[:,10,10]=-9999
    v[:,10,0]=99
    ent=[("grid",shape,(2,8,11),tr,"EPSG:4326","m",v)]
    specs=[Spec("missing",world_point(tr,"EPSG:4326",10.5,10.5)),
           Spec("missing_area",world_point(tr,"EPSG:4326",10.5,10.5),
                geometry=world_geometry(tr,"EPSG:4326",box(9.75,9.75,10.25,10.25))),
           Spec("partial",world_point(tr,"EPSG:4326",52.5,10.5),
                geometry=world_geometry(tr,"EPSG:4326",box(51.25,9.25,55.75,11.75)))]
    for mode in ["union","tiled"]:
        a,_,_,_,_=run_direct(ent,specs,mode)
        assert np.isnan(a[:2]).all() and (a[2]==1).all(),(mode,a)
        print("REGIONAL_CLIP_NODATA_PASS",mode)

def global_cases():
    for lon0 in [-180,0]:
        tr=Affine(1.,0,lon0,0,-1.,10.)
        ent=[("world",(3,20,360),(2,5,15),tr,"EPSG:4326")]
        if lon0==-180:
            g=MultiPolygon([box(-179.75,.25,-178.25,1.75),box(178.25,.25,179.75,1.75)])
            p=Point(-179.5,.5)
            point_value=9000
        else:
            g=box(-1.25,.25,.75,1.75)
            p=Point(-.5,.5)
            point_value=9359
        if lon0==0:
            native=ZarrReader(store=make_store(ent))
            try:
                native.get_curves("world",[p.x],[p.y],"floor")
            except TypeError as e:
                print("NATIVE_GLOBAL_SEQUENCE_COUNTEREXAMPLE",str(e))
            else:
                raise AssertionError("expected pinned native list modulo failure")
            native_point=native.get_curves("world",np.asarray([p.x]),np.asarray([p.y]),"floor")[0]
            assert np.array_equal(native_point[0],expected_band(3,point_value))
        specs=[Spec("point",p),Spec("periodic_area",p,geometry=g)]
        expected=np.stack([expected_band(3,point_value),expected_band(3,9359)])
        for mode in ["union","tiled"]:
            got,m,_,_,bounds=run_direct(ent,specs,mode)
            assert np.array_equal(got,expected),(lon0,got,expected)
            assert np.all(bounds)
            print("GLOBAL_PERIODIC_PASS",lon0,mode,json.dumps(m))
    for interpolation,geometry,reason in [
        ("floor",box(-179,-1,179,1),"unsplit antimeridian"),
        ("linear",box(-1,-1,1,1),"nonfloor area"),
    ]:
        try:
            run_direct(ent,[Spec("guard",Point(0,0),geometry=geometry,interpolation=interpolation)],"union")
        except UnsupportedSampling as e:
            assert reason in str(e)
            print("EXPLICIT_GUARD",str(e))
        else:
            raise AssertionError(reason)

def provider_paths():
    # Install same spatial executor into legacy cascade and request-local
    # cascade; no change to the upstream selector/temporal resolver.
    tr=Affine(100,0,1200000,0,-100,5800000)
    t2=Affine(100,0,1203200,0,-100,5800000)
    shape=(3,64,64)
    ch=(2,8,8)
    resources=[resource("regional",{"ssp245":[2030]}),
               resource("wide",{"ssp245":[2030],"ssp585":[2030]})]
    entries=[("regional/ssp245_2030",shape,ch,tr,"EPSG:3857","m",np.full(shape,10,dtype=np.float32)),
             ("wide/ssp245_2030",shape,ch,t2,"EPSG:3857","m",np.full(shape,100,dtype=np.float32)),
             ("wide/ssp585_2030",shape,ch,t2,"EPSG:3857","m",np.full(shape,200,dtype=np.float32))]
    p=world_point(tr,"EPSG:3857",40.5,10.5)
    q=world_point(tr,"EPSG:3857",80.5,10.5)
    r=[req(p,"ssp245",geometry=world_geometry(tr,"EPSG:3857",box(38.25,9.25,42.75,11.75))),
       req(p,"ssp585"),req(q,"ssp585")]
    def invoke(cls,planner,resources,entries,requests):
        model=cls(resource_selector=Selector(resources),scenario_year_resolver=resolve_exact_year,
                  store=make_store(entries),mode="B")
        provider=model.hazard_data_providers[next(iter(model.hazard_data_providers))]
        provider.sampling_executor=planner
        responses=model.get_hazard_data(requests)
        return [signature(responses[x]) for x in requests],provider
    def event3(v,prefix,units="m"):
        return ("event",(v,v,v),(10.,20.,30.),units,prefix+"/{scenario}_{year}")
    for planner in [general_plan,tiled_plan]:
        legacy,_=invoke(ResearchModel,planner,resources,entries,r)
        sparse,_=invoke(SparseModel,planner,resources,entries,r)
        verify("LEGACY_CASCADE_GENERAL",legacy,[event3(10.,"regional"),("failed","out of bounds"),event3(200.,"wide")])
        verify("REQUEST_LOCAL_CASCADE_GENERAL",sparse,[event3(10.,"regional"),event3(200.,"wide"),event3(200.,"wide")])
    # Same concrete historical proxy and exact future request must share path.
    rsc=[resource("alias",{"ssp585":[2030]})]
    ent=[("alias/ssp585_2030",shape,ch,tr,"EPSG:3857")]
    rr=[req(p,"historical",year=-1),req(p,"ssp585",year=2030)]
    val,provider=invoke(SparseModel,general_plan,rsc,ent,rr)
    assert val[0]==val[1] and provider.trace["concrete_reads"]==1
    print("HISTORICAL_ALIAS_SHARED",json.dumps(provider.trace))
    # Distinct resource units: native coverage merge refuses one pair with
    # incompatible units; request-local policy returns per-request units.
    # This is a policy boundary, not an approved change.
    rsc=[resource("regional",{"ssp585":[2030]}),resource("wide",{"ssp585":[2030]})]
    ent=[("regional/ssp585_2030",shape,ch,tr,"EPSG:3857","m",np.ones(shape)),
         ("wide/ssp585_2030",shape,ch,t2,"EPSG:3857","cm",np.ones(shape)*100)]
    rr=[req(p),req(q)]
    try:
        invoke(ResearchModel,general_plan,rsc,ent,rr)
    except ValueError as e:
        assert "inconsistent units" in str(e)
        print("LEGACY_CROSS_RESOURCE_UNITS",str(e))
    else:
        raise AssertionError("legacy units gate not exercised")
    val,_=invoke(SparseModel,general_plan,rsc,ent,rr)
    verify("REQUEST_LOCAL_UNITS_POLICY",val,[event3(1.,"regional"),event3(100.,"wide","cm")])


def scaled_provider():
    # Multi-source projected raster with 4096 actual requests, interleaved
    # scenarios and point/shape requests. Independently known constant values.
    tr=Affine(100,0,1200000,0,-100,5800000)
    t2=Affine(100,0,1225600,0,-100,5800000)
    shape=(4,260,512)
    ch=(2,64,64)
    crs="EPSG:3857"
    resources=[resource("regional",{"ssp245":[2030]}),
               resource("wide",{"ssp245":[2030],"ssp585":[2030]})]
    entries=[("regional/ssp245_2030",shape,ch,tr,crs,"m",np.full(shape,10,dtype=np.float32)),
             ("wide/ssp245_2030",shape,ch,t2,crs,"m",np.full(shape,100,dtype=np.float32)),
             ("wide/ssp585_2030",shape,ch,t2,crs,"m",np.full(shape,200,dtype=np.float32))]
    requests=[]
    legacy_want=[]
    sparse_want=[]
    def response(v,path):
        return ("event",tuple([float(v)]*4),(10.,20.,30.,40.),"m",path+"/{scenario}_{year}")
    for i in range(64):
        for j in range(64):
            x=6.5+12*j
            y=2.5+4*i
            p=world_point(tr,crs,x,y)
            g=world_geometry(tr,crs,box(x-1.25,y-1.25,x+1.25,y+1.25)) if (i+j)%3==0 else None
            s="ssp245" if (i+j)%2==0 else "ssp585"
            requests.append(req(p,s,geometry=g))
            if s=="ssp245":
                want=response(10,"regional") if x<512 else response(100,"wide")
                legacy_want.append(want)
                sparse_want.append(want)
            else:
                legacy_want.append(("failed","out of bounds") if x<512 else response(200,"wide"))
                sparse_want.append(("failed","no data available") if x<256 else response(200,"wide"))
    for mode,cls,want in [("legacy",ResearchModel,legacy_want),("request_local",SparseModel,sparse_want)]:
        for execution,planner in [("union",general_plan),("tiled",tiled_plan)]:
            store=make_store(entries)
            model=cls(resource_selector=Selector(resources),scenario_year_resolver=resolve_exact_year,
                      store=store,mode="B")
            provider=model.hazard_data_providers[next(iter(model.hazard_data_providers))]
            provider.sampling_executor=planner
            start=time.perf_counter()
            resp=model.get_hazard_data(requests)
            elapsed=time.perf_counter()-start
            actual=[signature(resp[r]) for r in requests]
            assert actual==want,(mode,execution,[(i,a,b) for i,(a,b) in enumerate(zip(actual,want)) if a!=b][:3])
            print("SCALED_PROVIDER_PASS",json.dumps({"policy":mode,"execution":execution,"requests":len(actual),
                  "events":sum(a[0]=="event" for a in actual),"wall_s":elapsed,**chunks(store)}))

def bench_inputs(workload):
    tr=Affine(100,0,1200000,0,-100,5800000)
    crs="EPSG:3857"
    if workload=="4096_mixed":
        shape,ch=(4,512,768),(2,64,64)
    else:
        shape,ch=(4,768,1024),(2,64,64)
    specs=[]
    rng=np.random.default_rng(1201)
    for i in range(4096 if workload=="4096_mixed" else 512):
        x=float(rng.integers(4,shape[2]-4))+.5
        y=float(rng.integers(4,shape[1]-4))+.5
        p=world_point(tr,crs,x,y)
        g=world_geometry(tr,crs,box(x-2.25,y-1.25,x+2.25,y+1.25)) if i%4==0 else None
        specs.append(Spec(str(i),p,geometry=g))
    if workload=="large_shape":
        g=world_geometry(tr,crs,box(20.25,20.25,shape[2]-20.25,shape[1]-20.25))
        specs.append(Spec("large_polygon",world_point(tr,crs,shape[2]/2,shape[1]/2),geometry=g))
    return [("benchmark",shape,ch,tr,crs)],specs

def bench_one(workload,mode):
    entries,specs=bench_inputs(workload)
    store=make_store(entries)
    reader=ZarrReader(store=store)
    metrics={}
    rss0=unix_resource.getrusage(unix_resource.RUSAGE_SELF).ru_maxrss
    cpu0=time.process_time()
    start=time.perf_counter()
    v,l,u,idx,units,bounds=reader._sync(general_plan(reader,"benchmark",specs,with_metadata=True,
                                                 execution=mode,metrics=metrics))
    wall=time.perf_counter()-start
    cpu=time.process_time()-cpu0
    rss=unix_resource.getrusage(unix_resource.RUSAGE_SELF).ru_maxrss
    vals=np.array([v[s.name] for s in specs],dtype=np.float64)
    assert np.all(bounds) and np.isfinite(vals).all()
    digest=hashlib.sha256(vals.tobytes()).hexdigest()
    print(json.dumps(dict(workload=workload,mode=mode,n=len(specs),digest=digest,
                          logical=l,unique=u,wall_s=wall,cpu_s=cpu,peak_rss_kib=rss,pre_rss_kib=rss0,
                          **chunks(store),**metrics)))

def benchmark():
    for workload in ["4096_mixed","large_shape"]:
        rows=[]
        for rep in range(3):
            order=["union","tiled"]
            random.Random(100+rep).shuffle(order)
            for mode in order:
                cp=subprocess.run([sys.executable,__file__,"--bench-one",workload,mode],
                                  check=True,text=True,capture_output=True)
                r=json.loads(cp.stdout.strip().splitlines()[-1])
                rows.append(r)
                print("GENERAL_BENCH_RAW",json.dumps(r))
        assert len({r["digest"] for r in rows})==1
        assert len({r["chunk_gets"] for r in rows})==1
        assert all(r["chunk_gets"]==r["unique_chunks"] for r in rows)
        assert len({r["unique"] for r in rows})==1
        for mode in ["union","tiled"]:
            m=[r for r in rows if r["mode"]==mode]
            result={k:statistics.median(r[k] for r in m) for k in ["logical","unique","chunk_gets","selection_calls",
                "max_raw_read_bytes","wall_s","cpu_s","peak_rss_kib","pre_rss_kib"]}
            print("GENERAL_BENCH_MEDIAN",json.dumps({"workload":workload,"mode":mode,"n":m[0]["n"],**result}))
    print("PHASE4_GENERAL_BENCH_PASS")

if __name__=="__main__":
    if len(sys.argv)>1 and sys.argv[1]=="--bench-one":
        bench_one(sys.argv[2],sys.argv[3])
    elif len(sys.argv)>1 and sys.argv[1]=="--benchmark":
        benchmark()
    else:
        grid_cases()
        global_cases()
        provider_paths()
        scaled_provider()
        print("PHASE4_GENERAL_CONTRACT_PASS")
