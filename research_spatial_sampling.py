"""Research-only: shape-list vs explicit spatial sampling dependencies.
Pinned native Zarr reader, deterministic independent raster oracle.
Not a production patch; source ownership and year interpolation are not changed.
"""
import collections
from dataclasses import dataclass
import json
import re
import warnings
import numpy as np
import shapely
from shapely.geometry import Point, box, MultiPolygon, Polygon
from shapely.affinity import affine_transform
import zarr
from physrisk.data.zarr_reader import ZarrReader
from physrisk.api.v1.hazard_data import HazardResource, ScenarioYears
from physrisk.data.pregenerated_hazard_model import ZarrHazardModel
from physrisk.data.scenario_year_resolution import resolve_exact_year
from physrisk.kernel.hazard_model import HazardDataRequest, HazardEventDataResponse
from physrisk.kernel.hazards import RiverineInundation
from tests.data.test_hazard_model_store import create_test_array

STEP=1/1024
SOURCES=["full/ssp245_2030","full/ssp585_2030"]

class CountingStore(zarr.storage.MemoryStore):
    def __init__(self,*a,**kw):
        super().__init__(*a,**kw)
        self.chunk_gets=collections.Counter()
    def with_read_only(self,read_only=False):
        clone=super().with_read_only(read_only)
        clone.chunk_gets=self.chunk_gets
        return clone
    async def get(self,key,*a,**kw):
        if re.search(r"/\d+\.\d+\.\d+$",key):
            self.chunk_gets[key]+=1
        return await super().get(key,*a,**kw)

def dataset():
    store=CountingStore()
    root=zarr.open_group(store=store,mode="w",zarr_format=2)
    y,x=np.indices((64,64))
    for i,path in enumerate(SOURCES):
        z=create_test_array(root,path,shape=(2,64,64),chunks=(2,8,8))
        z.attrs.update({"transform_mat3x3":[STEP,0.,0.,0.,-STEP,64*STEP,0.,0.,1.],
                        "index_values":[10.,100.],"crs":"epsg:4326","units":"m"})
        v=(100*y+x+10000*i).astype(np.float32)
        a=np.stack([v,v+10000])
        a[:,20,20]=-9999
        z[:]=a
    store.chunk_gets.clear()
    return store

def xy(x,y):
    return Point(x*STEP,(64-y)*STEP)
def rect(x0,y0,x1,y1):
    return box(x0*STEP,(64-y1)*STEP,x1*STEP,(64-y0)*STEP)

@dataclass(frozen=True)
class Spec:
    name: str
    point: Point
    source: str=SOURCES[0]
    geometry: object=None
    buffer: int|None=None
    interpolation: str="floor"
    def shape(self):
        if self.geometry is not None:
            return self.geometry
        if self.buffer:
            # Preserve the exact native legacy model-buffer conversion.
            return self.point.buffer(ZarrReader._get_equivalent_buffer_in_arc_degrees(
                self.point.y,self.buffer))
        return self.point
    @property
    def is_point(self):
        return self.geometry is None and self.buffer is None

def pair(v):
    return [float(v),float(v+10000)]

def chunks(store):
    return {"chunk_gets":sum(store.chunk_gets.values()),
            "unique_chunks":len(store.chunk_gets)}

def equal(actual,expected):
    return np.allclose(actual,expected,equal_nan=True,rtol=0,atol=1e-6)

def report(name,actual,expected):
    ok=equal(actual,expected)
    print(name,json.dumps({"match":bool(ok),"actual":np.asarray(actual).tolist(),
                           "expected":np.asarray(expected).tolist()},allow_nan=True))
    return ok

# Version A: model Joe's suggested shape list via native Zarr max reader.
# A retains Cartesian source/shape pairs to represent the current provider.
# This is an experimental interpretation, not maintainers' implemented patch.
def A(specs,cartesian=False):
    store=dataset()
    reader=ZarrReader(store=store)
    results={}
    planned=0
    for path in sorted({s.source for s in specs}):
        for mode in sorted({s.interpolation for s in specs if s.source==path}):
            group=[s for s in specs if s.interpolation==mode and (cartesian or s.source==path)]
            planned+=len(group)
            curves,indices,units=reader.get_max_curves(path,[s.shape() for s in group],mode)
            assert list(indices)==[10.,100.] and units=="m"
            results.update({s.name:curve for s,curve in zip(group,curves) if s.source==path})
    return np.array([results[s.name] for s in specs]),dict(chunks(store),logical_reads=planned)

# B: retain each operation and source identity; only union raw pixel dependencies.
# This floor-area implementation deliberately specifies grid-sample maxima, not
# cell-intersection maxima or an approved new scientific coverage policy.
# The regional EPSG:4326 fixture does not exercise geographic wrapping/projection.
def area_cells(z,shape):
    transform,crs=ZarrReader._get_spatial_metadata(z)
    assert crs.lower()=="epsg:4326" and z.shape==(2,64,64)
    mat=np.array(~transform).reshape(3,3).transpose()[:,:-1].reshape(6)
    g=affine_transform(shape,mat)
    if g.is_empty:
        return np.empty((2,0),dtype=int)
    x0,y0,x1,y1=g.bounds
    xx,yy=np.meshgrid(np.arange(max(0,int(np.ceil(x0))),min(z.shape[2]-1,int(np.floor(x1)))+1),
                      np.arange(max(0,int(np.ceil(y0))),min(z.shape[1]-1,int(np.floor(y1)))+1))
    inside=shapely.intersects_xy(g,xx,yy)
    cells=np.array([xx[inside],yy[inside]],dtype=int)
    if cells.shape[1]==0:
        # Match the legacy bbox-centre fallback for tiny, in-bounds shapes,
        # but do not wrap a regional raster or sample a fully external geometry.
        if not g.intersects(box(0,0,z.shape[2],z.shape[1])):
            return cells
        x,y=np.floor([(x0+x1)/2,(y0+y1)/2]).astype(int)
        if 0<=x<z.shape[2] and 0<=y<z.shape[1]:
            cells=np.array([[x],[y]])
    return cells

async def plan_source(reader,path,specs,*,with_metadata=False):
    z=await reader._get_array(path)
    indices,_=reader.get_index_values(z)
    n=len(indices)
    if not with_metadata:
        assert list(indices)==[10.,100.] and z.attrs["units"]=="m"
    point_bounds=[]
    reads=[]
    reductions=[]
    for s in specs:
        if s.is_point:
            coords,bounds,selection=reader._curves_selection(z,n,[s.point.x],[s.point.y],s.interpolation)
            point_bounds.append(bool(bounds[0]))
            def reduce(data,coords=coords,bounds=bounds,mode=s.interpolation):
                return reader._curves_from_data(data,coords,bounds,n,mode)[0]
        else:
            point_bounds.append(True)  # geometry coverage ownership remains a separate provider policy
            assert s.interpolation=="floor","area interpolation needs separate scientific validation"
            coords=area_cells(z,s.shape())
            selection=reader._floor_selection(z.shape,coords,n)
            def reduce(data):
                if not data.size:
                    return np.full(n,np.nan)
                clean=reader._handle_legacy_nans(data.copy()).reshape(-1,n)
                with warnings.catch_warnings():
                    warnings.simplefilter("ignore",RuntimeWarning)
                    return np.nanmax(clean,axis=0)
        shape=selection[0].shape
        reads.append(np.ravel_multi_index(tuple(v.reshape(-1) for v in selection),z.shape))
        reductions.append((s.name,shape,reduce))
    logical=np.concatenate(reads)
    unique,inverse=np.unique(logical,return_inverse=True)
    raw=(await z.get_coordinate_selection(np.unravel_index(unique,z.shape))
         if len(unique) else np.empty(0))
    reconstructed=raw[inverse]
    results={}
    start=0
    for cells,(name,shape,reduce) in zip(reads,reductions):
        end=start+len(cells)
        results[name]=reduce(reconstructed[start:end].reshape(shape).copy())
        start=end
    if with_metadata:
        return results, len(logical), len(unique), np.asarray(indices), z.attrs.get("units","default"), np.asarray(point_bounds)
    return results, len(logical),len(unique)

def B(specs):
    store=dataset()
    reader=ZarrReader(store=store)
    values={}
    logical=unique=0
    for path in sorted({s.source for s in specs}):
        r,l,u=reader._sync(plan_source(reader,path,[s for s in specs if s.source==path]))
        values.update(r)
        logical+=l
        unique+=u
    return np.array([values[s.name] for s in specs]),dict(chunks(store),logical_reads=len(specs),
                                                        scalar_dependencies=logical,unique_scalar_dependencies=unique)

class Selector:
    def hazard_indicators(self):
        return {RiverineInundation:["flood_depth"]}
    def get_resources(self,hazard_type,indicator_id,hint=None):
        return [HazardResource(hazard_type=hazard_type.__name__,indicator_id=indicator_id,
            path="full/{scenario}_{year}",scenarios=[ScenarioYears(id=s,years=[2030]) for s in ("ssp245","ssp585")],
            units="m",indicator_model_gcm="",display_name="",description="")]

def native(specs):
    model=ZarrHazardModel(resource_selector=Selector(),store=dataset(),scenario_year_resolver=resolve_exact_year)
    requests=[HazardDataRequest(RiverineInundation,s.point.x,s.point.y,indicator_id="flood_depth",
        scenario="ssp245",year=2030,buffer=s.buffer,geometry=s.geometry) for s in specs]
    rs=model.get_hazard_data(requests)
    assert all(isinstance(rs[r],HazardEventDataResponse) for r in requests), [str(rs[r]) for r in requests]
    return np.array([rs[r].intensities for r in requests])

def candidate_A(name,specs,expected,cartesian=False):
    try:
        out,m=A(specs,cartesian)
        ok=report(name,out,expected)
        print(name,"metrics",json.dumps(m))
        return ok
    except Exception as e:
        print(name,"ERROR",type(e).__name__,str(e))
        return False

def main():
    p=xy(10.5,10.5)
    items=[Spec("point",p),Spec("buffer0",p,buffer=0),Spec("buffer500",p,buffer=500),
           Spec("horizontal",p,geometry=rect(8.25,9.25,12.75,11.75)),
           Spec("vertical",p,geometry=rect(9.25,8.25,11.75,12.75))]
    expected=np.array([pair(v) for v in [1010,1010,1511,1112,1211]])
    base=native(items)
    assert not report("BASELINE_mixed_buffer_and_geometry",base,expected)
    base_reverse=native(items[::-1])[::-1]
    assert not report("BASELINE_reversed",base_reverse,expected)
    order=[2,0,1,3,4]
    base_buffer_first=native([items[i] for i in order])[np.argsort(order)]
    assert not report("BASELINE_buffer_first",base_buffer_first,expected)
    assert not equal(base_buffer_first,base)
    candidate_A("A_mixed_geometry",items,expected)
    b,m=B(items)
    assert report("B_mixed_geometry",b,expected)
    print("B_mixed_geometry metrics",json.dumps(m))
    assert equal(B(items[::-1])[0][::-1],expected)
    print("B_permutation PASS")
    # Legacy sentinel is no measurement, not a negative hazard intensity.
    missing=[Spec("point_missing",xy(20.125,20.125)),
             Spec("area_missing",xy(20.125,20.125),geometry=rect(19.75,19.75,20.25,20.25))]
    expected_missing=np.full((2,2),np.nan)
    candidate_A("A_legacy_nodata",missing,expected_missing)
    assert report("B_legacy_nodata",B(missing)[0],expected_missing)
    # Linear point operation has a distinct native pixel centre convention.
    linear=[Spec("linear_center",p,interpolation="linear"),
            Spec("linear_quarter",xy(10.75,10.5),interpolation="linear")]
    expected_linear=np.array([pair(1010),pair(1010.25)])
    candidate_A("A_linear_points",linear,expected_linear)
    independent=ZarrReader(store=dataset()).get_curves(SOURCES[0],
        [s.point.x for s in linear],[s.point.y for s in linear],"linear")[0]
    assert equal(independent,expected_linear)
    # B uses both a linear point and an area operation on the same array/read.
    combo=linear+[items[3]]
    assert report("B_linear_and_floor_shared",B(combo)[0],np.vstack([expected_linear,expected[3]]))
    # Complex floor shapes: hole excludes high corner; multi-part max is separate.
    ext=rect(30.25,30.25,34.75,34.75)
    hole=rect(32.75,32.75,34.5,34.5)
    complex_shapes=[Spec("hole",xy(32.5,32.5),geometry=Polygon(ext.exterior.coords,[hole.exterior.coords])),
                    Spec("multi",xy(35.5,35.5),geometry=MultiPolygon(
                        [rect(30.25,30.25,32.75,32.75),rect(37.25,37.25,39.75,39.75)]))]
    expected_complex=np.array([pair(3432),pair(3939)])
    candidate_A("A_complex_floor",complex_shapes,expected_complex)
    assert report("B_complex_floor",B(complex_shapes)[0],expected_complex)
    # Explicit provisional regional coverage policy; no longitude wrap.
    edge=[Spec("partial",xy(63.5,10.5),geometry=rect(62.25,9.25,66.25,11.75)),
          Spec("external",xy(65.5,10.5),geometry=rect(64.25,9.25,66.25,11.75))]
    edge_expected=np.array([pair(1163),[np.nan,np.nan]])
    candidate_A("A_regional_edge",edge,edge_expected)
    assert report("B_regional_edge_candidate_policy",B(edge)[0],edge_expected)
    # Source ownership already resolved in this synthetic workload. Two source
    # arrays with disjoint chunks; compare same outputs and actual reads.
    sparse=[]
    expected_sparse=[]
    for i,y in enumerate(range(0,64,8)):
        for j,x in enumerate(range(0,64,8)):
            k=(i+j)%2
            source=SOURCES[k]
            q=xy(x+2.5,y+2.5)
            sparse.append(Spec(f"p{i}_{j}",q,source=source))
            expected_sparse.append(pair(100*(y+2)+(x+2)+10000*k))
            sparse.append(Spec(f"a{i}_{j}",q,source=source,geometry=rect(x+1.25,y+1.25,x+3.75,y+3.75)))
            expected_sparse.append(pair(100*(y+3)+(x+3)+10000*k))
    expected_sparse=np.array(expected_sparse)
    a,am=A(sparse,cartesian=True)
    fair,af=A(sparse,cartesian=False)
    b,bm=B(sparse)
    for label,actual in [("A_cartesian",a),("A_exact",fair),("B",b)]:
        for i,(got,want) in enumerate(zip(actual,expected_sparse)):
            if not equal(got,want):
                raise AssertionError((label,sparse[i].name,got.tolist(),want.tolist()))
    print("SPARSE same outputs",json.dumps({"A_cartesian":am,"A_exact":af,"B":bm}))
    assert bm["chunk_gets"]==af["chunk_gets"]<am["chunk_gets"]
    assert bm["unique_scalar_dependencies"]<bm["scalar_dependencies"]
    print("SPATIAL_RESEARCH_PASS")

if __name__=="__main__":
    main()
