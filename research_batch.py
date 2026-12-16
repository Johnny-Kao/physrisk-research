"""Decision batch: independent research prototypes, never upstream changes."""
import copy
import inspect
import json
import resource
import sys
import textwrap
import time
from unittest.mock import patch
import numpy as np
from scipy import stats, special
import research_t1 as t1
from physrisk.kernel import impact_aggregator as ia
from physrisk.kernel.assets import Asset
from physrisk.kernel.hazards import RiverineInundation, Wind
from physrisk.kernel.impact import AssetImpactResult, ImpactKey
from physrisk.kernel.impact_distrib import ImpactDistrib
from physrisk.kernel.financial_model import DefaultFinancialModel
from physrisk.kernel.risk import QuantityType
from tests.risk_models.test_portfolio_models import TestFinancialDataProvider
from physrisk.kernel.hazard_model import HazardEventDataResponse
from physrisk.vulnerability_models import thermal_power_generation_models as thermal

# A: preserve all public Aggregator behavior; private simulation variants only.
class NoContrib(ia.Aggregator):
    def aggregate(self, asset, hazard_type, quantity, values, slice=None):
        for key in self.key_provider.get_aggregation_keys(asset,hazard_type,quantity):
            pool = self.aggregation_pools.get(key)
            if pool is None:
                pool = self.aggregation_pools[key] = np.zeros(self.size if self.size is not None else values.shape)
            if slice is None:
                pool += values
            else:
                pool[slice] += values

class ReuseZero(ia.Aggregator):
    def zero(self, shape=None):
        if shape is not None:
            return super().zero(shape)
        for pool in self.aggregation_pools.values():
            pool.fill(0)

class Combined(NoContrib, ReuseZero):
    pass

def aggregation(mode):
    cls={"A0":ia.Aggregator,"A1":NoContrib,"A2":ReuseZero,"A3":Combined}[mode]
    fm=DefaultFinancialModel(data_provider=TestFinancialDataProvider(),downtime_config=[])
    data=[]
    for n, fraction, batch in [(100,0.1,128),(1000,0.1,256),(1000,1.0,256),(1000,0.1,1024)]:
        impacts={}
        for i in range(n):
            a=Asset(id=f"a{i}",latitude=0.,longitude=0.,aggregation_id=str(i%3))
            for hazard in [RiverineInundation,Wind]:
                active=i < n*fraction
                edges=np.array([0.1,0.2,0.4,0.8]) if active else np.array([0.,0.])
                probs=np.array([.005,.004,.001]) if active else np.array([0.])
                impacts[ImpactKey(asset=a,hazard_type=hazard,scenario="historical",key_year=None)]=[AssetImpactResult(impact=ImpactDistrib(hazard,edges,probs,""))]
        def run(candidate):
            with patch.object(ia,"Aggregator",cls if candidate else original_agg):
                return ia.aggregate_impacts(impacts,fm,"historical",None,n_events=2048,event_batch_sz=batch)
        a,b=run(False),run(True)
        assert a.keys()==b.keys()
        for k in a:
            np.testing.assert_array_equal(a[k].values,b[k].values)
            np.testing.assert_equal(a[k].mean,b[k].mean)
            np.testing.assert_equal(a[k].semi_standard_deviation,b[k].semi_standard_deviation)
        del a,b
        data.append({"assets":n,"active_fraction":fraction,"batch":batch,**t1.paired(lambda:run(False),lambda:run(True),2)})
    return data

original_agg=ia.Aggregator

def matrix_all(self,edges):
    funcs=self.impact_cdfs
    if not funcs or not all(type(f) is t1.Beta and f.scale==1.0 for f in funcs):
        return t1.original_matrix(self,edges)
    cdf=stats.beta.cdf(edges[None,:],np.array([f.a for f in funcs])[:,None],np.array([f.b for f in funcs])[:,None])
    return cdf[:,1:]-cdf[:,:-1]

def matrix_special(self,edges):
    funcs=self.impact_cdfs
    if not funcs or not all(type(f) is t1.Beta and f.scale==1.0 for f in funcs) or not np.all(np.isfinite(edges)&(edges>=0)&(edges<=1)):
        return t1.batch_matrix(self,edges)
    cdf=special.betainc(np.array([f.a for f in funcs])[:,None],np.array([f.b for f in funcs])[:,None],edges[None,:])
    return cdf[:,1:]-cdf[:,:-1]

def beta(mode):
    matrix={"B1":matrix_all,"B2":t1.batch_matrix,"B3":matrix_special}[mode]
    model=t1.re.RealEstateRiverineInundationModel()
    asset=t1.RealEstateAsset(latitude=32.6,longitude=-87.7,location="Asia",type="Buildings/Industrial")
    data=[]
    for bins in [4,9,16,32]:
        response=HazardEventDataResponse(np.geomspace(2,1000,bins),np.linspace(.05,2.,bins))
        def run(candidate):
            with patch.object(t1.re,"checked_beta_distrib",t1.factory if candidate else t1.original_factory),patch.object(t1.VulnMatrixProvider,"to_prob_matrix",matrix if candidate else t1.original_matrix):
                return [model.get_distributions(asset,[response])[0].prob_matrix for _ in range(200)]
        a,b=run(False),run(True)
        delta=float(np.max(np.abs(np.asarray(a)-np.asarray(b))))
        np.testing.assert_array_equal(a,b)
        data.append({"bins":bins,"max_delta":delta,**t1.paired(lambda:run(False),lambda:run(True),3)})
    # Generic user callbacks: preserve invocation order and errors (strict gate).
    calls=[]
    def cb(i):
        def f(x):
            calls.append(i)
            return np.zeros_like(x)
        return f
    obj=t1.VulnMatrixProvider(np.arange(3),[cb(0),cb(1),cb(2)])
    matrix(obj,np.array([0.,1.]))
    assert calls==[0,1,2]
    return data

def copula(mode):
    cls=thermal.ThermalPowerGenerationWaterTemperatureModel
    source=textwrap.dedent(inspect.getsource(cls.get_impact))
    start=source.index("    if (\n        impact_scale_for_recirculating_steam_unit")
    stop=source.index("    intake_water_temperature_probability_bins = (",start)
    block=source[start:stop]
    pstart=source.index("    intake_water_temperature_probability_bins_for_recirculating_steam_unit = (",stop)
    cstart=source.index("    curves: List[VulnerabilityCurve] = []",pstart)
    cstop=source.index("    impact_distrib_by_curve:",cstart)
    probs=source[pstart:cstart]
    curves=source[cstart:cstop]
    guard="    if any(curve.asset_type == 'Steam/Recirculating' for curve in curves):\n"
    if mode=="C2":
        # Vectorized candidate: replace list evaluation with masked joint CDF, preserving edge clipping.
        inner=block.index("        intake_water_temperature_intensities_for_recirculating_steam_unit = np.array(")
        block=block[:inner]+"""        x = intake_water_temperature_intensities
        interior = (x > 0.0) & (x < 1.0)
        result = np.clip(x,0.,1.)
        if np.any(interior):
            points = np.column_stack((norm.ppf(x[interior]),np.full(np.count_nonzero(interior),gaussian_threshold)))
            result[interior] = self.gaussian_copula.cdf(points)/impact_scale_for_recirculating_steam_unit
        intake_water_temperature_intensities_for_recirculating_steam_unit = result

"""
    candidate_source=source[:start]+source[stop:pstart]+curves+guard+textwrap.indent(block+probs,"    ")+source[cstop:]
    ns=dict(vars(thermal))
    exec(compile(candidate_source,"<research-copula>","exec"),ns)
    candidate=ns["get_impact"]
    original=cls.get_impact
    responses=[t1.HazardParameterDataResponse(np.linspace(45,1,16),np.linspace(10,40,16)),
        t1.HazardParameterDataResponse(np.linspace(50,0,16),np.linspace(10,40,16)),
        t1.HazardParameterDataResponse(np.linspace(300,10,16),np.linspace(10,40,16)),
        t1.HazardParameterDataResponse(np.linspace(300,0,16),np.linspace(10,40,16))]
    types=["Gas","Gas/Gas","Gas/Steam","Gas/Steam/Dry","Gas/Steam/OnceThrough","Gas/Steam/Recirculating"]
    assets=[t1.ThermalPowerGeneratingAsset(latitude=32.6,longitude=-87.7,location="North America",capacity=1288.4,type=x) for x in types]
    model=cls()
    def run(fn, assets, n):
        model.gaussian_copula.random_state=np.random.default_rng(123)
        return [fn(model,a,responses) for _ in range(n) for a in assets]
    data=[]
    for label,group in [("all",assets),("needed",[assets[0],assets[2],assets[5]]),("unneeded",[assets[1],assets[3],assets[4]])]:
        a,b=run(original,group,2),run(candidate,group,2)
        for x,y in zip(a,b):
            np.testing.assert_array_equal(x._impact_bin_edges,y._impact_bin_edges)
            np.testing.assert_array_equal(x._probabilities,y._probabilities)
        data.append({"mix":label,**t1.paired(lambda:run(original,group,30),lambda:run(candidate,group,30),3)})
    return data

if __name__=="__main__":
    import os,traceback
    mode=sys.argv[1]
    try:
        result={"status":"PASS","cases":aggregation(mode) if mode.startswith("A") else beta(mode) if mode.startswith("B") else copula(mode)}
    except Exception as e:
        traceback.print_exc()
        result={"status":"HOLD","error":repr(e)}
    result["process_peak_rss_kib"]=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    os.makedirs("evidence",exist_ok=True)
    with open(f"evidence/{mode}.json","w") as f: json.dump(result,f,indent=2)
    print(mode,json.dumps(result))
    # HOLD is explicit evidence, not a workflow/setup failure.
