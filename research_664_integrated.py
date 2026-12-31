"""Decision harness for direct #664 integration; candidate is native class, A is a research comparator."""
import asyncio
from collections import defaultdict
import hashlib
import json
import resource as unix_resource
import statistics
import subprocess
import sys
import time

import numpy as np
from affine import Affine
from shapely.geometry import box
from physrisk.data.pregenerated_hazard_model import ZarrHazardModel
from physrisk.data.scenario_year_resolution import resolve_exact_year, InterpolatedYearResolver
from physrisk.data.zarr_reader import ZarrReader, SamplingSpec
from physrisk.kernel.hazards import RiverineInundation
from research_legacy_shape import legacy_max_curves_selection, legacy_max_curves_from_data
from research_spatial_provider import ResearchModel, Selector, resource, req, signature, event, store_for, verify
from research_spatial_sampling import chunks, xy, rect
from research_spatial_general import bench_inputs, make_store, world_point, world_geometry, expected_band, general_plan

# A is the prior shape-list interpretation, not Joe's final implementation.
# Restore its former grouping only on the research subclass, since the
# production candidate deliberately preserves scalar buffers for custom providers.
async def comparator_batch(self, requests):
    groups = defaultdict(list)
    for r in requests:
        groups[(r.hazard_type, r.indicator_id, r.hint.group_key() if r.hint else None)].append(r)
    results = await asyncio.gather(*(
        self._get_batch_data(hazard_type, indicator, batch[0].hint, batch)
        for (hazard_type, indicator, _), batch in groups.items()
    ))
    return {r: value for group in results for r, value in group.items()}

ResearchModel._get_hazard_data_in_batches = comparator_batch

def model_for(store, resources, mode="candidate", resolver=resolve_exact_year):
    opts = dict(resource_selector=Selector(resources), scenario_year_resolver=resolver, store=store)
    if mode == "candidate":
        return ZarrHazardModel(**opts)
    model = ResearchModel(**opts, mode=mode)
    if mode == "A":
        reader = model.hazard_data_providers[RiverineInundation]._reader
        async def legacy_shape_read(set_id, shapes, interpolation):
            async def execute():
                z = await reader._get_array(set_id)
                indices, _ = reader.get_index_values(z)
                image, counts, selection = await asyncio.to_thread(legacy_max_curves_selection, z, len(indices), shapes, interpolation)
                data = await z.get_coordinate_selection(selection)
                values = await asyncio.to_thread(legacy_max_curves_from_data, data, image, counts, len(indices), interpolation)
                return values, np.asarray(indices), z.attrs.get("units", "default")
            return await reader._async(execute())
        reader.get_max_curves_async = legacy_shape_read
    return model

def run(store, resources, requests, mode="candidate", resolver=resolve_exact_year):
    model = model_for(store, resources, mode, resolver)
    t, c = time.perf_counter(), time.process_time()
    answers = model.get_hazard_data(requests)
    elapsed, cpu = time.perf_counter()-t, time.process_time()-c
    result = [signature(answers[r]) for r in requests]
    return result, dict(wall_s=elapsed, cpu_s=cpu, peak_rss_kib=unix_resource.getrusage(unix_resource.RUSAGE_SELF).ru_maxrss, **chunks(store))

def oracles():
    # Same coordinate, independent radii and two geometries.
    raster = np.stack([100*np.indices((64,64))[0] + np.indices((64,64))[1] + b*10000 for b in range(2)]).astype(np.float32)
    p = xy(10.5,10.5)
    requests = [req(p), req(p,buffer=0), req(p,buffer=500),
                req(p,geometry=rect(8.25,9.25,12.75,11.75)),
                req(p,geometry=rect(9.25,8.25,11.75,12.75))]
    rs=[resource("grid",{"ssp585":[2030]})]
    entries=[("grid/ssp585_2030",0,raster,"m")]
    expected=[event((x,x+10000),"grid") for x in [1010,1010,1511,1112,1211]]
    for order in (requests, requests[::-1]):
        got, measurements=run(store_for(entries),rs,order)
        verify("CANDIDATE_MIXED",got,expected if order is requests else expected[::-1])
        assert measurements["chunk_gets"] == measurements["unique_chunks"], measurements
        print("CANDIDATE_MIXED_READS",json.dumps(measurements))
    # Preserve baseline floor area sentinel behavior; point normalizes sentinel.
    missing=raster.copy()
    missing[:,10,10]=-9999
    got,_=run(store_for([("grid/ssp585_2030",0,missing,"m")]),rs,
              [req(p),req(p,geometry=rect(9.75,9.75,10.25,10.25))])
    verify("CANDIDATE_NODATA",got,[event((0.,),"grid",(100,)),event((-9999.,-9999.),"grid")])
    # Legacy third-party provider gets scalar buffers; never new keywords.
    native = model_for(store_for(entries), rs)
    delegate = native.hazard_data_providers[RiverineInundation]
    class LegacyProvider:
        def __init__(self): self.buffers=[]
        async def get_data(self, longitudes, latitudes, *, indicator_id, scenarios, years, hint=None, buffer=None):
            self.buffers.append(buffer)
            return await delegate.get_data(longitudes,latitudes,indicator_id=indicator_id,scenarios=scenarios,years=years,hint=hint,buffer=buffer)
    legacy=LegacyProvider()
    native.hazard_data_providers[RiverineInundation]=legacy
    old=native.get_hazard_data(requests[:3])
    assert [signature(old[r]) for r in requests[:3]]==expected[:3]
    assert set(legacy.buffers)=={None,0,500},legacy.buffers
    print("CUSTOM_PROVIDER_SCALAR_CONTRACT_PASS")
    # Cross-scenario fallback MUST remain the existing batch ownership policy.
    rs=[resource("regional",{"ssp245":[2030]}),resource("wide",{"ssp245":[2030],"ssp585":[2030]})]
    entries=[("regional/ssp245_2030",0,10,"m"),("wide/ssp245_2030",32,100,"m"),("wide/ssp585_2030",32,200,"m")]
    p,q=xy(40.5,10.5),xy(80.5,10.5)
    requests=[req(p,"ssp245",geometry=rect(38.25,9.25,42.75,11.75)),req(p,"ssp585"),req(q,"ssp585")]
    got,_=run(store_for(entries),rs,requests)
    verify("CANDIDATE_LEGACY_CASCADE",got,[event((10.,10.),"regional"),("failed","out of bounds"),event((200.,200.),"wide")])
    # Max each source year first, then interpolate. Shared sources must not multiply reads.
    early=np.zeros((2,64,64),dtype=np.float32); late=early.copy()
    early[:,10,10]=[10,20]; late[:,10,12]=[10,20]
    rs=[resource("time",{"ssp585":[2030,2050]})]
    entries=[("time/ssp585_2030",0,early,"m"),("time/ssp585_2050",0,late,"m")]
    p=xy(10.5,10.5); g=rect(9.25,9.25,12.75,11.75)
    rr=[req(p,year=2040,geometry=g),req(p,year=2040)]
    got,m=run(store_for(entries),rs,rr,resolver=InterpolatedYearResolver())
    verify("CANDIDATE_TEMPORAL_ORDER",got,[event((10.,20.),"time"),event((5.,10.),"time")])
    assert m["chunk_gets"] == m["unique_chunks"], m
    # Rotated raster independent oracle.
    tr=Affine(250,20,4321000,10,-250,3210000); crs="EPSG:3035"
    entries=[("grid",(5,47,61),(2,9,12),tr,crs)]
    p=world_point(tr,crs,10.5,10.5); g=world_geometry(tr,crs,box(8.25,9.25,12.75,11.75))
    reader=ZarrReader(store=make_store(entries))
    v,b,_,_=reader._sync(reader._get_sampled_curves("grid",[SamplingSpec(p.x,p.y),SamplingSpec(p.x,p.y,geometry=g)],"floor"))
    np.testing.assert_allclose(v,[expected_band(5,10010),expected_band(5,11012)],atol=.02,rtol=0)
    assert np.all(b)
    print("CANDIDATE_ROTATED_ORACLE_PASS")
    # Direct native WRI model: model-defined radius and asset geometry coexist.
    from physrisk.kernel.assets import ThermalPowerGeneratingAsset
    from physrisk.vulnerability_models.thermal_power_generation_models import (
        ThermalPowerGenerationRiverineInundationModel, ThermalPowerGenerationInundationModel,
    )
    r=xy(32.5,32.5)
    thermal=np.ones((2,64,64),dtype=np.float32)
    thermal[:,32,37]=[9,12]
    vm=ThermalPowerGenerationRiverineInundationModel()
    zero=ThermalPowerGenerationInundationModel(hazard_type=RiverineInundation,indicator_id="flood_depth",buffer=0)
    assets=[
        (vm,ThermalPowerGeneratingAsset(longitude=r.x,latitude=r.y)),
        (zero,ThermalPowerGeneratingAsset(longitude=r.x,latitude=r.y)),
        (vm,ThermalPowerGeneratingAsset(wkt_geometry=rect(30.25,30.25,34.75,34.75).wkt)),
        (vm,ThermalPowerGeneratingAsset(longitude=r.x,latitude=r.y,buffer=250)),
        (vm,ThermalPowerGeneratingAsset(wkt_geometry=r.wkt)),
    ]
    requests=[q for model,a in assets for q in model.get_data_requests(a,scenario="ssp585",year=2030)]
    got,m=run(store_for([("thermal/ssp585_2030",0,thermal,"m")]),[resource("thermal",{"ssp585":[2030]})],requests)
    expected=[event(v,"thermal") for v in [(9.,12.),(1.,1.),(1.,1.),(1.,1.),(1.,1.)] for _ in range(2)]
    verify("CANDIDATE_WRI_BUFFER_CONTRACT",got,expected)
    assert m["chunk_gets"]==m["unique_chunks"],m

    # Global longitude conventions and explicit antimeridian split shape.
    from shapely.geometry import MultiPolygon, Point
    for lon0 in [-180,0]:
        tr=Affine(1.,0,lon0,0,-1.,10.)
        entries=[("world",(3,20,360),(2,5,15),tr,"EPSG:4326")]
        if lon0==-180:
            g=MultiPolygon([box(-179.75,.25,-178.25,1.75),box(178.25,.25,179.75,1.75)])
            p=Point(-179.5,.5)
            pv=9000
        else:
            g=box(-1.25,.25,.75,1.75)
            p=Point(-.5,.5)
            pv=9359
        reader=ZarrReader(store=make_store(entries))
        got,b,_,_=reader._sync(reader._get_sampled_curves("world",[SamplingSpec(p.x,p.y),SamplingSpec(p.x,p.y,geometry=g)],"floor"))
        np.testing.assert_array_equal(got,[expected_band(3,pv),expected_band(3,9359)])
        assert np.all(b)
        print("CANDIDATE_GLOBAL_PERIODIC_PASS",lon0)

    # Nonfloor interpolation: retain existing point and area reducers, with one shared read.
    tr=Affine(.01,0,-10,0,-.01,45)
    entries=[("grid",(2,37,53),(1,8,11),tr,"EPSG:4326")]
    p=world_point(tr,"EPSG:4326",10.75,10.75)
    g=world_geometry(tr,"EPSG:4326",box(8.25,9.25,12.75,11.75))
    for mode in ["linear","max","min"]:
        store=make_store(entries)
        reader=ZarrReader(store=store)
        native_point=reader.get_curves("grid",np.array([p.x]),np.array([p.y]),mode)[0]
        native_area=reader.get_max_curves("grid",[g],mode)[0]
        async def legacy_interpolated():
            z=await reader._get_array("grid")
            n=len(reader.get_index_values(z)[0])
            image,counts,selection=legacy_max_curves_selection(z,n,[g],mode)
            data=await z.get_coordinate_selection(selection)
            return legacy_max_curves_from_data(data,image,counts,n,mode)
        np.testing.assert_allclose(native_area,reader._sync(legacy_interpolated()),rtol=0,atol=0,equal_nan=True)
        store.chunk_gets.clear()
        got,b,_,_=reader._sync(reader._get_sampled_curves("grid",[SamplingSpec(p.x,p.y),SamplingSpec(p.x,p.y,geometry=g)],mode))
        m=chunks(store)
        assert m["chunk_gets"] == m["unique_chunks"], m
        np.testing.assert_allclose(got,np.vstack([native_point,native_area]),rtol=0,atol=0,equal_nan=True)
        assert np.all(b)
        print("CANDIDATE_NONFLOOR_NATIVE_PARITY",mode,m)

    # Both generic model factories follow the already-established WRI rule.
    from physrisk.kernel.assets import Asset
    from physrisk.kernel.vulnerability_model import VulnerabilityModel, DeterministicVulnerabilityModel
    from physrisk.kernel.impact_distrib import ImpactType
    class GenericModel(VulnerabilityModel):
        def applies_to(self, asset):
            return True
        def get_impact_curve(self, intensity_bin_centres, asset):
            raise NotImplementedError
    point_asset = Asset(latitude=r.y,longitude=r.x)
    shape_asset = Asset(wkt_geometry=rect(30.25,30.25,34.75,34.75).wkt)
    for model in [
        GenericModel(hazard_type=RiverineInundation, indicator_id="flood_depth", impact_type=ImpactType.damage, impact_bin_edges=np.array([0.,1.]), buffer=1000),
        DeterministicVulnerabilityModel(hazard_type=RiverineInundation, indicator_id="flood_depth", impact_type=ImpactType.damage, damage_curve_intensities=[0.,1.], damage_curve_impacts=[0.,1.],buffer=1000),
    ]:
        pp=model.get_data_requests(point_asset,scenario="ssp585",year=2030)
        gg=model.get_data_requests(shape_asset,scenario="ssp585",year=2030)
        assert pp.buffer==1000 and pp.geometry is None
        assert gg.buffer is None and gg.geometry.equals(shape_asset.geometry)
    print("C3_GENERIC_BUFFER_GEOMETRY_PASS")

    # Public floor shape API and mixed floor sampling share the same plan.
    # Use ordinary interior geometry to prove native reference parity.
    tr=Affine(.01,0,-10,0,-.01,45)
    entries=[("grid",(2,37,53),(1,8,11),tr,"EPSG:4326")]
    p=world_point(tr,"EPSG:4326",10.75,10.75)
    g=world_geometry(tr,"EPSG:4326",box(8.25,9.25,12.75,11.75))
    reader=ZarrReader(store=make_store(entries))
    async def legacy_floor():
        z=await reader._get_array("grid")
        n=len(reader.get_index_values(z)[0])
        image,counts,selection=legacy_max_curves_selection(z,n,[g],"floor")
        data=await z.get_coordinate_selection(selection)
        return legacy_max_curves_from_data(data,image,counts,n,"floor")
    legacy=reader._sync(legacy_floor())
    native=reader.get_max_curves("grid",[g],"floor")[0]
    np.testing.assert_array_equal(native,legacy)
    print("C3_PUBLIC_FLOOR_PARITY_PASS")

    # Empty shape lists previously failed at the coordinate selector, rather
    # than returning a fabricated zero-risk result. Preserve exception type,
    # including the original dataset validation order and no chunk reads.
    empty_store=make_store(entries)
    empty_reader=ZarrReader(store=empty_store)
    import pytest
    async def legacy_empty(mode):
        z=await empty_reader._get_array("grid")
        n=len(empty_reader.get_index_values(z)[0])
        return legacy_max_curves_selection(z,n,[],mode)
    for mode in ("floor","linear","max","min"):
        with pytest.raises(IndexError):
            empty_reader._sync(legacy_empty(mode))
        with pytest.raises(IndexError):
            empty_reader.get_max_curves("grid",[],mode)
        with pytest.raises(IndexError):
            asyncio.run(empty_reader.get_max_curves_async("grid",[],mode))
    with pytest.raises(ValueError):
        empty_reader.get_max_curves("grid",[],"invalid")
    with pytest.raises(KeyError):
        empty_reader.get_max_curves("missing",[],"floor")
    assert chunks(empty_store)["chunk_gets"]==0,chunks(empty_store)
    print("C3_EMPTY_SHAPE_CONTRACT_PASS")


    # Drive the tiled executor directly on the project's delay/count store.
    # This tests concurrency and cancellation without a huge allocation.
    from tests.data.test_zarr_reader import slow_store_with_chunked_arrays
    from physrisk.data.zarr_reader import _SpatialDependencyPlan, _tile_execute, configure_zarr_concurrency
    configure_zarr_concurrency(max_chunks_in_flight=3)
    slow=slow_store_with_chunked_arrays({"array":4})
    slow.stats.delay_s=.02
    reader=ZarrReader(slow)
    async def tiled():
        z=await reader._get_array("array")
        plan=await asyncio.to_thread(_SpatialDependencyPlan.compile,reader,z,[SamplingSpec(20.,20.,geometry=box(1.,1.,39.,39.))],1,"floor")
        return await _tile_execute(reader,z,plan.samples,1)
    try:
        np.testing.assert_array_equal(reader._sync(tiled()),[[1.]])
        assert slow.stats.max_in_flight==3,slow.stats.max_in_flight
        print("C3_TILE_EXISTING_LIMITER_PASS",slow.stats.max_in_flight)
        slow.stats.delay_s=10.
        async def cancel():
            task=asyncio.create_task(reader._async(tiled()))
            await asyncio.sleep(.2)
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                return
            raise AssertionError("tiled read not cancelled")
        asyncio.run(cancel())
        assert slow.stats.cancelled.wait(5)
        print("C3_TILE_CANCEL_PASS")
    finally:
        configure_zarr_concurrency()

    # Full native calculate_impacts, including custom vulnerability models.
    from research_phase5_integration import data_fixture, assets_for, get_run, compare
    resources,entries=data_fixture()
    assets=assets_for(128,True)
    reference,rm=get_run(assets,resources,entries,True,"union","details")
    candidate,cm=get_run(assets,resources,entries,True,"native","details")
    counts,error=compare(reference,candidate,"details")
    assert rm["logical_requests"]==cm["logical_requests"] and cm["custom_calls"]==rm["custom_calls"]>0
    print("CANDIDATE_FULL_PIPELINE",json.dumps(dict(counts=counts,max_mean_error=error,reference=rm,candidate=cm)))
    print("CANDIDATE_CORRECTNESS_PASS")

def benchmark_one(workload,mode):
    entries,specs=bench_inputs(workload)
    entries=[("bench/ssp585_2030",*entries[0][1:])]
    requests=[req(s.point,geometry=s.geometry,buffer=s.buffer) for s in specs]
    rs=[resource("bench",{"ssp585":[2030]})]
    got,m=run(make_store(entries),rs,requests,mode)
    assert all(x[0]=="event" for x in got),got[:2]
    digest=hashlib.sha256(json.dumps(got,sort_keys=True).encode()).hexdigest()
    print("BENCH_WORKER "+json.dumps(dict(workload=workload,mode=mode,n=len(requests),digest=digest,**m)),flush=True)

def benchmark():
    for workload in ("4096_mixed","large_shape"):
        rows=[]
        for trial in range(3):
            modes=("A","candidate") if trial%2==0 else ("candidate","A")
            for mode in modes:
                cp=subprocess.run([sys.executable,__file__,"--worker",workload,mode],capture_output=True,text=True,check=True)
                r=json.loads(next(l for l in cp.stdout.splitlines() if l.startswith("BENCH_WORKER ")).split(" ",1)[1])
                rows.append(r)
                print("BENCH_RAW",json.dumps(r),flush=True)
        assert len({r["digest"] for r in rows})==1, rows
        for mode in ("A","candidate"):
            mm=[r for r in rows if r["mode"]==mode]
            med={k:statistics.median(r[k] for r in mm) for k in ("cpu_s","wall_s","peak_rss_kib","chunk_gets","unique_chunks")}
            print("BENCH_MEDIAN",json.dumps(dict(workload=workload,mode=mode,n=mm[0]["n"],**med)),flush=True)
        assert all(r["chunk_gets"] == r["unique_chunks"] for r in rows if r["mode"]=="candidate"),rows
    print("CANDIDATE_BENCH_PASS",flush=True)

if __name__=="__main__":
    if len(sys.argv)>1 and sys.argv[1]=="--worker":
        benchmark_one(sys.argv[2],sys.argv[3])
    elif len(sys.argv)>1 and sys.argv[1]=="--benchmark":
        benchmark()
    else:
        oracles()
