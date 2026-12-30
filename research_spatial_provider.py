"""Phase 2: integrate explicit sampling specs into native provider call path.

Only research subclasses; no changes to upstream source files.
Native cascade ownership, weighted year aggregation, missing/response policies
and path provenance are reused. ResearchModel copies the pinned _get_batch_data
method with only the sampling key and argument changed. No source-demand
optimization in this experiment: the Cartesian provider contract is retained.
"""
from contextvars import ContextVar
import json
import numpy as np
import shapely
from shapely.geometry import Point
import zarr

from research_spatial_sampling import (
    STEP, xy, rect, Spec, CountingStore, plan_source, equal, chunks
)
from physrisk.api.v1.hazard_data import HazardResource, ScenarioYears
from physrisk.data.hazard_data_provider import CascadingHazardDataProvider, HazardDataHint, DataSourcingError
from physrisk.data.pregenerated_hazard_model import ZarrHazardModel
from physrisk.data.scenario_year_resolution import ScenarioYear, resolve_exact_year, InterpolatedYearResolver
from physrisk.data.zarr_reader import ZarrReader
from physrisk.kernel.hazard_model import (
    HazardDataRequest, HazardDataResponse, HazardDataFailedResponse,
    HazardEventDataResponse, HazardParameterDataResponse
)
from physrisk.kernel.hazards import Hazard, RiverineInundation, IndicatorData, indicator_data
from physrisk.kernel.assets import ThermalPowerGeneratingAsset
from physrisk.vulnerability_models.thermal_power_generation_models import (
    ThermalPowerGenerationInundationModel, ThermalPowerGenerationRiverineInundationModel
)
from tests.data.test_hazard_model_store import create_test_array

class ResearchProvider(CascadingHazardDataProvider):
    """Carry per-coordinate specs through native cascade using task-local scope.
    A: direct geometry list. B: shared raw read with separate logical reducers.
    ContextVars are research glue, not a recommended API.
    """
    def __init__(self,*args,mode,**kwargs):
        super().__init__(*args,**kwargs)
        self.mode=mode
        self.all_specs=ContextVar("all_specs")
        self.covered_specs=ContextVar("covered_specs")
        self.trace=[]

    async def get_data(self,*args,sampling_specs,**kwargs):
        token=self.all_specs.set(sampling_specs)
        try:
            return await super().get_data(*args,**kwargs)
        finally:
            self.all_specs.reset(token)

    async def get_scenarios_and_years(self,coverage_mask,*args,**kwargs):
        covered=[s for s,keep in zip(self.all_specs.get(),coverage_mask) if keep]
        token=self.covered_specs.set(covered)
        try:
            return await super().get_scenarios_and_years(coverage_mask,*args,**kwargs)
        finally:
            self.covered_specs.reset(token)

    async def get_single_item(self,source_scenario_year,latitudes,longitudes,buffer,concrete_path):
        specs=self.covered_specs.get()
        assert len(specs)==len(latitudes)==len(longitudes)
        assert all(s.point.x==lon and s.point.y==lat for s,lon,lat in zip(specs,longitudes,latitudes))
        assert all(s.buffer is None or 0<=s.buffer<=1000 for s in specs)
        if self.mode=="A":
            values,indices,units=await self._reader.get_max_curves_async(
                concrete_path,[s.shape() for s in specs],self._interpolation)
            return source_scenario_year,values,None,indices,units
        values,logical,unique,indices,units,bounds=await self._reader._async(
            getattr(self,"sampling_executor",plan_source)(self._reader,concrete_path,specs,with_metadata=True))
        self.trace.append((concrete_path,len(specs),logical,unique))
        return source_scenario_year,np.array([values[s.name] for s in specs]),bounds,indices,units

class ResearchModel(ZarrHazardModel):
    def __init__(self,*,resource_selector,scenario_year_resolver,store,mode,**kwargs):
        reader=ZarrReader(store=store)
        super().__init__(resource_selector=resource_selector,scenario_year_resolver=scenario_year_resolver,
                         reader=reader,**kwargs)
        self.hazard_data_providers={
            h:ResearchProvider(h,resource_selector,scenario_year_resolver,zarr_reader=reader,
                               interpolation=kwargs.get("interpolation","floor"),mode=mode)
            for h in resource_selector.hazard_indicators()
        }

    async def _get_batch_data(
        self,
        hazard_type: type[Hazard],
        indicator_id: str,
        hint: HazardDataHint | None,
        batch: list[HazardDataRequest],
    ) -> dict[HazardDataRequest, HazardDataResponse]:
        """Retrieve and unpack one batch of compatible hazard data requests."""
        responses: dict[HazardDataRequest, HazardDataResponse] = {}
        sampling_point_index: dict[tuple[float, float, int | None, bytes | None], int] = {}
        is_event = indicator_data(hazard_type, indicator_id) == IndicatorData.EVENT
        nan_is_zero = (hazard_type, indicator_id) in self._nan_is_zero
        nan_is_no_data = (hazard_type, indicator_id) in self._nan_is_no_data
        non_negative = nan_is_zero
        for request in batch:
            sampling_point = (request.latitude, request.longitude, request.buffer,
                              request.geometry.wkb if request.geometry is not None else None)
            if sampling_point not in sampling_point_index:
                sampling_point_index[sampling_point] = len(sampling_point_index)

        scenarios = list(dict.fromkeys(request.scenario for request in batch))
        years = list(
            dict.fromkeys(
                request.year for request in batch if request.scenario != "historical"
            )
        )
        latitudes = np.array([latitude for latitude, _, _, _ in sampling_point_index])
        longitudes = np.array([longitude for _, longitude, _, _ in sampling_point_index])

        hazard_data_provider = self.hazard_data_providers.get(hazard_type)
        if hazard_data_provider is None:
            no_provider_err = Exception(
                f"no hazard data provider for hazard type {hazard_type.__name__}"
            )
            return {
                request: HazardDataFailedResponse(err=no_provider_err)
                for request in batch
            }

        sampling_specs = [Spec(str(i), Point(lon, lat),
                               geometry=shapely.from_wkb(wkb) if wkb is not None else None,
                               buffer=buffer, interpolation=hazard_data_provider._interpolation)
                          for i, (lat, lon, buffer, wkb) in enumerate(sampling_point_index)]
        results = await hazard_data_provider.get_data(
            longitudes,
            latitudes,
            indicator_id=indicator_id,
            scenarios=scenarios,
            years=years,
            hint=hint,
            sampling_specs=sampling_specs,
        )

        for request in batch:
            key = ScenarioYear(
                request.scenario,
                -1 if request.scenario == "historical" else request.year,
            )
            result = results.get(key)
            if result is None:
                responses[request] = HazardDataFailedResponse(
                    reason="no data available"
                )
                continue

            sampling_point = (request.latitude, request.longitude, request.buffer,
                              request.geometry.wkb if request.geometry is not None else None)
            index = sampling_point_index[sampling_point]
            if not bool(result.coverage_mask[index]):
                responses[request] = HazardDataFailedResponse(reason="out of bounds")
                continue

            indices_length = int(result.indices_length[index])
            values = result.values[index, :indices_length]
            indices = result.indices[index, :indices_length]
            if is_event:
                valid = ~np.isnan(values)
                valid_periods, valid_intensities = indices[valid], values[valid]
                if len(valid_periods) == 0:
                    valid_periods, valid_intensities = np.array([100]), np.array([0])
                responses[request] = HazardEventDataResponse(
                    valid_periods,
                    valid_intensities.astype(dtype="float64"),
                    result.units,
                    result.paths[index],
                )
            else:
                if nan_is_no_data and np.any(np.isnan(values)):
                    responses[request] = HazardDataFailedResponse(
                        reason="unexpected nan"
                    )
                    continue
                if nan_is_zero:
                    values[np.isnan(values)] = 0.0
                if non_negative:
                    values[values < 0.0] = 0.0
                responses[request] = HazardParameterDataResponse(
                    values.astype(dtype="float64"),
                    indices,
                    result.units,
                    result.paths[index],
                )

        return responses


def resource(prefix,scenarios,units="m"):
    return HazardResource(hazard_type="RiverineInundation",indicator_id="flood_depth",
        path=prefix+"/{scenario}_{year}",
        scenarios=[ScenarioYears(id=s,years=years) for s,years in scenarios.items()],
        units=units,indicator_model_gcm="",display_name="",description="")

class Selector:
    def __init__(self,resources):self.resources=resources
    def hazard_indicators(self):return {RiverineInundation:["flood_depth"]}
    def get_resources(self,hazard_type,indicator_id,hint=None):return self.resources

def store_for(entries):
    """entries: (concrete path, origin raster x, 2x64x64 values or scalar, units)"""
    store=CountingStore()
    root=zarr.open_group(store=store,mode="w",zarr_format=2)
    for path,x_origin,values,units in entries:
        arr=create_test_array(root,path,shape=(2,64,64),chunks=(2,8,8))
        arr.attrs.update({"transform_mat3x3":[STEP,0.,x_origin*STEP,0.,-STEP,64*STEP,0.,0.,1.],
                          "index_values":[10.,100.],"crs":"epsg:4326","units":units})
        if np.isscalar(values):
            arr[:]=np.full((2,64,64),values,dtype=np.float32)
        else:
            arr[:]=np.asarray(values,dtype=np.float32)
    store.chunk_gets.clear()
    return store

def req(p,scenario="ssp585",year=2030,*,buffer=None,geometry=None):
    return HazardDataRequest(RiverineInundation,p.x,p.y,indicator_id="flood_depth",
        scenario=scenario,year=year,buffer=buffer,geometry=geometry)

def signature(resp):
    if isinstance(resp,HazardDataFailedResponse):
        return ("failed",resp.reason)
    assert isinstance(resp,HazardEventDataResponse)
    return ("event",tuple(resp.intensities.tolist()),tuple(resp.return_periods.tolist()),resp.units,resp.path)

def event(values,path,indices=(10.,100.)):
    return ("event",tuple(values),indices,"m",path+"/{scenario}_{year}")

def fetch(mode,resources,entries,requests,resolver=resolve_exact_year,*,pair_local=False):
    store=store_for(entries)
    cls=ZarrHazardModel if mode=="native" else ResearchModel
    kwargs={} if mode=="native" else {"mode":mode}
    model=cls(resource_selector=Selector(resources),scenario_year_resolver=resolver,store=store,**kwargs)
    if pair_local:
        # Candidate alternate ownership: resolve per scenario/year rather than
        # per Cartesian batch. Tested as a separate policy, not folded into B.
        groups={}
        for r in requests:
            groups.setdefault((r.scenario,r.year),[]).append(r)
        responses={}
        for group in groups.values():
            responses.update(model.get_hazard_data(group))
    else:
        responses=model.get_hazard_data(requests)
    return [signature(responses[r]) for r in requests],chunks(store)

def verify(label,actual,expected):
    assert actual==expected,(label,actual,expected)
    print(label,json.dumps(actual))

def scientific_buffer():
    p=xy(32.5,32.5)
    # 5 pixels (~0.5 km) away, outside actual plant footprint and 250m
    # convenience buffer, but inside legacy 1 km model sampling radius.
    raster=np.ones((2,64,64),dtype=np.float32)
    raster[:,32,37]=[9,12]
    rsc=[resource("thermal",{"ssp585":[2030]})]
    entries=[("thermal/ssp585_2030",0,raster,"m")]
    vm=ThermalPowerGenerationRiverineInundationModel()
    no_radius=ThermalPowerGenerationInundationModel(hazard_type=RiverineInundation,
                                                    indicator_id="flood_depth",buffer=0)
    asset=ThermalPowerGeneratingAsset(longitude=p.x,latitude=p.y)
    explicit=ThermalPowerGeneratingAsset(wkt_geometry=rect(30.25,30.25,34.75,34.75).wkt)
    asset_buffer=ThermalPowerGeneratingAsset(longitude=p.x,latitude=p.y,buffer=250)
    explicit_point=ThermalPowerGeneratingAsset(wkt_geometry=p.wkt)
    groups=[vm.get_data_requests(asset,scenario="ssp585",year=2030),
            no_radius.get_data_requests(asset,scenario="ssp585",year=2030),
            vm.get_data_requests(explicit,scenario="ssp585",year=2030),
            vm.get_data_requests(asset_buffer,scenario="ssp585",year=2030),
            vm.get_data_requests(explicit_point,scenario="ssp585",year=2030)]
    assert [g[0].buffer for g in groups]==[1000,0,None,None,None]
    assert [g[0].geometry is not None for g in groups]==[False,False,True,True,True]
    requests=[r for group in groups for r in group]
    expected=[event(v,"thermal") for v in [(9.,12.),(1.,1.),(1.,1.),(1.,1.),(1.,1.)] for _ in range(2)]
    assert fetch("native",rsc,entries,requests)[0]!=expected
    for mode in ["A","B"]:
        verify("THERMAL_"+mode,fetch(mode,rsc,entries,requests)[0],expected)
    verify("THERMAL_B_REVERSED",fetch("B",rsc,entries,requests[::-1])[0][::-1],expected)
    print("THERMAL_REQUEST_FORMS",json.dumps([(g[0].buffer,g[0].geometry.geom_type if g[0].geometry is not None else None) for g in groups]))

def year_order():
    early=np.zeros((2,64,64),dtype=np.float32)
    late=early.copy()
    early[:,10,10]=[10,20]
    late[:,10,12]=[10,20]
    resources=[resource("moving_hotspot",{"ssp585":[2030,2050]})]
    entries=[("moving_hotspot/ssp585_2030",0,early,"m"),("moving_hotspot/ssp585_2050",0,late,"m")]
    p=xy(10.5,10.5)
    g=rect(9.25,9.25,12.75,11.75)
    # Same footprint, moving hotspot. Native one-request Buffer 500m is an
    # independent legacy control; both peaks are in that buffer.
    requests=[req(p,year=y,geometry=g) for y in [2030,2040,2050,2060]] + [req(p,year=2040)]
    expected=[event((10.,20.),"moving_hotspot")]*4+[event((5.,10.),"moving_hotspot")]
    resolver=InterpolatedYearResolver()
    native=fetch("native",resources,entries,[req(p,year=2040,buffer=500)],resolver)[0]
    verify("YEAR_NATIVE_MAX_FIRST",native,[expected[1]])
    for mode in ["A","B"]:
        verify("YEAR_"+mode,fetch(mode,resources,entries,requests,resolver)[0],expected)
    # Independent exhaustive raster oracle for interpolate-first policy. The
    # max over a superset equals footprint max because both nonzero cells are inside.
    alt_mid=(0.5*early+0.5*late).max(axis=(1,2))
    alt_extra=(-0.5*early+1.5*late).max(axis=(1,2))
    assert equal(alt_mid,[5,10]) and equal(alt_extra,[15,30])
    print("YEAR_ORDER_COUNTEREXAMPLE",json.dumps({"max_first":[[10.,20.],[10.,20.]],
        "interpolate_first":[alt_mid.tolist(),alt_extra.tolist()]}))

def cascade():
    resources=[resource("regional",{"ssp245":[2030]}),
               resource("wide",{"ssp245":[2030],"ssp585":[2030]})]
    entries=[("regional/ssp245_2030",0,10,"m"),
             ("wide/ssp245_2030",32,100,"m"),("wide/ssp585_2030",32,200,"m")]
    points=[xy(x,10.5) for x in [10.5,40.5,80.5,100.5]]
    requests=[req(p,s) for p in points for s in ["ssp245","ssp585"]]
    out=("failed","out of bounds")
    expected=[event((10.,10.),"regional"),out,event((10.,10.),"regional"),out,
              event((100.,100.),"wide"),event((200.,200.),"wide"),out,out]
    for mode in ["native","A","B"]:
        verify("CASCADE_"+mode,fetch(mode,resources,entries,requests)[0],expected)
    # One and the same overlap request is independently resolvable by the
    # lower-priority resource, but batch-wide ownership blocks it.
    solo=fetch("native",resources,entries,[requests[3]])[0]
    verify("CASCADE_NATIVE_SINGLETON",solo,[event((200.,200.),"wide")])
    candidate=fetch("B",resources,entries,requests,pair_local=True)[0]
    expected_pair=expected.copy()
    expected_pair[3]=event((200.,200.),"wide")
    verify("CASCADE_PAIR_LOCAL_CANDIDATE",candidate,expected_pair)
    # A different geometry with identical centroid must remain independent.
    p=points[1]
    mixed=requests+[req(p,"ssp245",geometry=rect(38.25,9.25,42.75,11.75))]
    verify("CASCADE_B_MIXED",fetch("B",resources,entries,mixed)[0],expected+[event((10.,10.),"regional")])
    # Coverage check still uses centroid, not footprint: overlapping a source
    # is not claiming it if the centroid is outside. Partial clipping is not
    # mosaic fallback. These are distinct scientific ownership policies.
    g=rect(60.25,9.25,68.75,11.75)
    edge=req(g.centroid,"ssp245",geometry=g)
    verify("CASCADE_CENTROID_OUTSIDE_REGIONAL",fetch("B",resources,entries,[edge])[0],
           [event((100.,100.),"wide")])
    g2=rect(60.25,9.25,66.75,11.75)
    edge2=req(g2.centroid,"ssp245",geometry=g2)
    verify("CASCADE_PARTIAL_FOOTPRINT_NATIVE_OWNERSHIP",fetch("B",resources,entries,[edge2])[0],
           [event((10.,10.),"regional")])

def integrity():
    p=xy(40.5,10.5)
    # Missing data in a claimed resource does not cause fallback. Model's
    # existing acute-response behavior maps all missing to [0] at RP 100.
    resources=[resource("regional",{"ssp585":[2030]}),resource("wide",{"ssp585":[2030]})]
    entries=[("regional/ssp585_2030",0,-9999,"m"),("wide/ssp585_2030",32,20,"m")]
    expected=[event((0.,),"regional",(100,))]
    verify("MISSING_NATIVE_POINT",fetch("native",resources,entries,[req(p)])[0],expected)
    verify("MISSING_B_AREA",fetch("B",resources,entries,[req(p,geometry=rect(38.25,9.25,42.75,11.75))])[0],expected)
    # Native error and unit consistency contracts remain active in B.
    for mode in ["native","B"]:
        try:
            fetch(mode,resources,entries[1:],[req(p)])
        except DataSourcingError:
            print("MISSING_SOURCE_"+mode,"DataSourcingError")
        else:
            raise AssertionError("missing source did not propagate")
        rsc=[resource("time",{"ssp585":[2030,2050]})]
        units=[("time/ssp585_2030",0,10,"m"),("time/ssp585_2050",0,20,"cm")]
        try:
            fetch(mode,rsc,units,[req(p,year=2040)],InterpolatedYearResolver())
        except ValueError as e:
            assert "inconsistent units" in str(e),str(e)
            print("INTERPOLATION_UNITS_"+mode,str(e))
        else:
            raise AssertionError("unit mismatch did not propagate")
        shifted=[("time/ssp585_2030",0,10,"m"),("time/ssp585_2050",64,20,"m")]
        try:
            fetch(mode,rsc,shifted,[req(p,year=2040)],InterpolatedYearResolver())
        except ValueError as e:
            assert "inconsistent geographic coverage" in str(e),str(e)
            print("INTERPOLATION_COVERAGE_"+mode,str(e))
        else:
            raise AssertionError("coverage mismatch did not propagate")

if __name__=="__main__":
    scientific_buffer()
    year_order()
    cascade()
    integrity()
    print("PHASE2_SPATIAL_PROVIDER_PASS")
