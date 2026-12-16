"""Research-only decision probe; no production edits."""
import copy
import json
import time
from unittest.mock import patch
import numpy as np
from scipy import stats
from physrisk.kernel import vulnerability_model as vm
from physrisk.kernel.assets import RealEstateAsset, ThermalPowerGeneratingAsset
from physrisk.kernel.hazard_model import HazardParameterDataResponse
from physrisk.kernel.vulnerability_matrix_provider import VulnMatrixProvider
from physrisk.vulnerability_models import real_estate_models as re
from physrisk.vulnerability_models.thermal_power_generation_models import ThermalPowerGenerationWaterTemperatureModel

# Prototype retains original parameter arithmetic and fallback callable semantics.
original_factory = vm.checked_beta_distrib
original_matrix = VulnMatrixProvider.to_prob_matrix

class Beta:
    def __init__(self, a, b, scale):
        self.a, self.b, self.scale = a, b, scale
    def __call__(self, x):
        return stats.beta.cdf(x / self.scale, self.a, self.b)

def factory(mean, std, scaling_factor=1.0):
    if std == 0 or mean == 0 or mean == scaling_factor:
        return original_factory(mean, std, scaling_factor)
    cv = std / mean
    a = ((scaling_factor - mean) / (cv * cv) - mean) / scaling_factor
    b = a * (scaling_factor - mean) / mean
    if a <= 0 or b <= 0:
        return original_factory(mean, std, scaling_factor)
    return Beta(a, b, scaling_factor)

def batch_matrix(self, edges):
    rows = np.empty((len(self.intensity_bin_centres), len(edges)))
    beta_idx = []
    for i, cdf in enumerate(self.impact_cdfs):
        if type(cdf) is Beta and cdf.scale == 1.0:
            beta_idx.append(i)
        else:
            rows[i, :] = cdf(edges)
    if beta_idx:
        funcs = [self.impact_cdfs[i] for i in beta_idx]
        rows[beta_idx, :] = stats.beta.cdf(edges[None, :],
            np.array([f.a for f in funcs])[:, None],
            np.array([f.b for f in funcs])[:, None])
    return rows[:, 1:] - rows[:, :-1]

def paired(fn0, fn1, repeat=5):
    fn0(); fn1()
    times = [[], []]
    for k in range(repeat):
        for i in ([0,1,1,0] if k % 2 == 0 else [1,0,0,1]):
            start = time.perf_counter()
            (fn0, fn1)[i]()
            times[i].append(time.perf_counter()-start)
    return {"baseline":times[0], "candidate":times[1],
            "median_speedup":float(np.median(times[0])/np.median(times[1]))}

def beta_probe():
    model = re.RealEstateRiverineInundationModel()
    asset = RealEstateAsset(latitude=32.6, longitude=-87.7, location="Asia", type="Buildings/Industrial")
    edges = model.impact_bin_edges
    output = {}
    for bins in [4, 9, 16, 32]:
        centres = np.linspace(0.05, 2.0, bins)
        def baseline(n=200):
            return [model.get_impact_curve(centres, asset).to_prob_matrix(edges) for _ in range(n)]
        def candidate(n=200):
            with patch.object(re,"checked_beta_distrib",factory), patch.object(VulnMatrixProvider,"to_prob_matrix",batch_matrix):
                return baseline(n)
        np.testing.assert_array_equal(baseline(1), candidate(1))
        output[str(bins)] = paired(baseline,candidate)
    # Boundary matrix using original factory vs prototype. Include mixed and degenerate rows.
    rng = np.random.default_rng(12)
    for k in range(300):
        means = rng.uniform(0,1,12)
        stds = rng.uniform(0,0.6,12)
        means[:2] = [0,1]
        stds[2] = 0
        edges = np.array([-0.1,0,0.01,0.25,0.5,0.9,1,1.1,np.nan])
        centres = np.arange(12)
        old = VulnMatrixProvider(centres,[original_factory(m,s) for m,s in zip(means,stds)])
        new = VulnMatrixProvider(centres,[factory(m,s) for m,s in zip(means,stds)])
        np.testing.assert_array_equal(original_matrix(old,edges),batch_matrix(new,edges))
    return output

def copula_probe():
    # Actual model and deterministic synthetic hazard responses.
    model = ThermalPowerGenerationWaterTemperatureModel()
    responses = [HazardParameterDataResponse(np.linspace(45,1,16),np.linspace(10,40,16)),
        HazardParameterDataResponse(np.linspace(50,0,16),np.linspace(10,40,16)),
        HazardParameterDataResponse(np.linspace(300,10,16),np.linspace(10,40,16)),
        HazardParameterDataResponse(np.linspace(300,0,16),np.linspace(10,40,16))]
    types = ["Gas","Gas/Gas","Gas/Steam","Gas/Steam/Dry","Gas/Steam/OnceThrough","Gas/Steam/Recirculating"]
    assets = [ThermalPowerGeneratingAsset(latitude=32.6,longitude=-87.7,location="North America",capacity=1288.4,type=t) for t in types]
    original = model.gaussian_copula.cdf
    needs = []
    for a in assets:
        if a.turbine is None:
            curves = list(model.vulnerability_curves.values())
        elif a.cooling is not None:
            key = "/".join([a.turbine.name,a.cooling.name])
            curves = [model.vulnerability_curves[key]] if key in model.vulnerability_curves else []
        else:
            curves = model.vuln_curves_by_type.get(a.turbine,[])
        needs.append(any(c.asset_type=="Steam/Recirculating" for c in curves))
    # Diagnostic skip simulates removing expensive CDF only, not other preprocessing.
    def run(skip, n=1):
        model.gaussian_copula.random_state = np.random.default_rng(123)
        results=[]; count=0
        for _ in range(n):
            for a, need in zip(assets,needs):
                def cdf(x):
                    nonlocal count
                    count += 1
                    return original(x)
                with patch.object(model.gaussian_copula,"cdf",cdf if need or not skip else lambda x: 0.0):
                    result=model.get_impact(a,responses)
                results.append((result._impact_bin_edges.copy(),result._probabilities.copy()))
        state=copy.deepcopy(model.gaussian_copula.random_state.bit_generator.state)
        return results,count,state
    a,na,sa=run(False); b,nb,sb=run(True)
    delta=[float(np.max(np.abs(x[1]-y[1]))) if x[1].shape==y[1].shape else None for x,y in zip(a,b)]
    equal=[bool(np.array_equal(x[0],y[0],equal_nan=True) and np.array_equal(x[1],y[1],equal_nan=True)) for x,y in zip(a,b)]
    return {"types":types,"needs":needs,"baseline_calls":na,"candidate_calls":nb,
        "exact_equal":equal,"max_probability_delta":delta,"rng_state_equal":sa==sb,
        "timing":paired(lambda:run(False,20),lambda:run(True,20),3)}

if __name__ == "__main__":
    import os
    os.makedirs("evidence",exist_ok=True)
    results={}
    for name,probe in [("beta",beta_probe),("copula",copula_probe)]:
        try:
            results[name]=probe()
        except Exception as exc:
            import traceback
            traceback.print_exc()
            results[name]={"error":repr(exc)}
    print(json.dumps(results,indent=2))
    with open("evidence/t1.json","w") as f: json.dump(results,f,indent=2)
    raise SystemExit(any("error" in x for x in results.values()))
