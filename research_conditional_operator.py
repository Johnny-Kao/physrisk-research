"""Research-only conditional operator experiment; upstream numerical contract is oracle."""
import argparse, json, resource, time
import numpy as np
from physrisk.vulnerability_models.config_cdf_based_vuln_function import CDFBasedVulnerabilityFunction
from physrisk.vulnerability_models.config_based_vuln_model_acute import ConfigBasedVulnerabilityModelAcute
from physrisk.kernel.assets import Asset
from physrisk.kernel.hazards import Wind
from physrisk.kernel.hazard_model import HazardEventDataResponse
from physrisk.kernel.impact_distrib import ImpactType

def native(curve, edges, p):
    return curve.prob_matrix_for_indicator_bins(edges).T @ p

def dense_batch(curve, edges, p):
    # Preserve native midpoint CDF semantics, but remove per-row Python calls.
    e = curve.interpolate_cdfs(edges.ravel()).reshape(edges.shape[0],edges.shape[1],-1)
    mid = (e[:, :-1, :] + e[:, 1:, :]) * .5
    matrix = mid[:, :, 1:] - mid[:, :, :-1]
    return np.einsum("bnm,bn->bm", matrix, p)

def project(curve, edges, p):
    # Rows are independent. Grouping requires the SAME selected curve, not the same edges.
    # Only support finite float64, strictly increasing pillar grid; preserve native otherwise.
    grid = curve.haz_indicator
    cdf = curve.cdf
    if (edges.dtype != np.float64 or p.dtype != np.float64 or
        not np.all(np.isfinite(grid)) or not np.all(np.diff(grid) > 0) or
        not np.all(np.isfinite(cdf)) or not np.all(np.isfinite(edges)) or
        not np.all(np.isfinite(p))):
        return np.stack([native(curve, e, q) for e, q in zip(edges, p)])
    rows, n = edges.shape
    # Midpoint averaging commutes with weighted sum and CDF differencing.
    w = np.zeros_like(edges)
    w[:, :-1] += p * .5
    w[:, 1:] += p * .5
    right = np.searchsorted(grid, edges, side="left")
    extrap = right == len(grid)
    right[extrap] -= 1
    left = (right - 1) % len(grid)
    fraction = (edges - grid[left]) / (grid[right] - grid[left])
    fraction[extrap] = 1.0
    offsets = np.arange(rows)[:, None] * len(grid)
    weights = (
        np.bincount((offsets + left).ravel(), weights=(w * (1-fraction)).ravel(), minlength=rows*len(grid))
        + np.bincount((offsets + right).ravel(), weights=(w * fraction).ravel(), minlength=rows*len(grid))
    ).reshape(rows, len(grid))
    return weights @ np.diff(cdf, axis=1)

def make_curve(pillars, impact_bins, seed):
    rng = np.random.default_rng(seed)
    x = np.linspace(0, 100, pillars)
    y = np.linspace(0, 1, impact_bins+1)
    d = rng.uniform(.05, 1, size=(pillars, impact_bins))
    d /= d.sum(axis=1, keepdims=True)
    cdf = np.column_stack((np.zeros(pillars), np.cumsum(d, axis=1)))
    return CDFBasedVulnerabilityFunction("m/s", x, y, cdf, kind="cdf")

def verify():
    rng = np.random.default_rng(91)
    maxerr = 0.
    count = 0
    # Real upstream CDF constructor + native reduction, variable grids, repeated endpoints,
    # zero mass, probability mass below one, below/above grid, and mixed curve groups.
    for curve in [make_curve(9, 12, 0), make_curve(23, 50, 1),
                 CDFBasedVulnerabilityFunction("m/s", np.array([0., 30., 60., 100.]),
                     np.array([0., .25, .7, 1.]), np.array([0., .15, .12, 0.]), kind="beta")]:
        for n in [2, 9, 31, 128]:
            e = np.sort(rng.uniform(-5, 115, size=(64,n+1)), axis=1)
            e[:, -1] = e[:, -2]
            e[0] = np.linspace(0,100,n+1)
            p = rng.uniform(0,1,size=(64,n))
            p /= p.sum(axis=1,keepdims=True)
            p *= rng.uniform(0,1,size=(64,1))
            p[1] = 0
            want = np.stack([native(curve, a, b) for a,b in zip(e,p)])
            np.testing.assert_allclose(dense_batch(curve,e,p),want,rtol=1e-11,atol=2e-14)
            got = project(curve,e,p)
            np.testing.assert_allclose(got,want,rtol=1e-11,atol=2e-14)
            maxerr = max(maxerr, float(np.max(np.abs(got-want))))
            count += len(e)
        e = np.array([[0., 50., np.nan],[0., 20., 50.]])
        p = np.array([[.1,.2],[.4,.2]])
        np.testing.assert_allclose(project(curve,e,p), np.stack([native(curve,a,b) for a,b in zip(e,p)]),equal_nan=True)
    # Native model preprocessing (including non-monotonic repair and path metadata).
    curve = make_curve(9, 12, 4)
    class Selector:
        def select(self,*args): return curve
    model = ConfigBasedVulnerabilityModelAcute(hazard_class=Wind, indicator_id="max_speed",
              impact_type=ImpactType.damage, selector=Selector())
    asset = Asset(latitude=0.,longitude=0.)
    for s in range(12):
        rp = np.array([2.,5.,10.,50.,100.,500.])
        vals = np.array([10.,20.,30.,50.,70.,100.]) + s
        if s == 3: vals[3] = vals[2]-1
        response = HazardEventDataResponse(rp,vals,units="m/s",path=f"synthetic/{s}")
        actual, vul, event = model.get_impact_details(asset,[response])
        got = project(curve, np.asarray(vul.intensity_bins)[None,:], event.prob[None,:])[0]
        np.testing.assert_allclose(got, actual.probabilities, rtol=1e-11, atol=2e-14)
        assert actual.path == [response.path]
        count += 1
    print("DIFFERENTIAL",json.dumps(dict(rows=count,max_abs_error=maxerr,native_model_cases=12,nonfinite_fallback=3)))

def bench(mode, rows, n, m, chunk):
    curve = make_curve(23,m,0)
    rng = np.random.default_rng(123)
    start=time.perf_counter()
    cpu=time.process_time()
    checksum=0.
    for i in range(0,rows,chunk):
        b=min(chunk, rows-i)
        e=np.sort(rng.uniform(0,110,size=(b,n+1)),axis=1)
        p=rng.uniform(0,1,size=(b,n))
        p/=p.sum(axis=1,keepdims=True)
        if mode=="native":
            out=np.stack([native(curve,a,q) for a,q in zip(e,p)])
        elif mode=="dense":
            out=dense_batch(curve,e,p)
        else:
            out=project(curve,e,p)
        checksum+=float(out.sum())
    print("BENCH",json.dumps(dict(mode=mode,rows=rows,bins=n,impact_bins=m,chunk=chunk,wall=time.perf_counter()-start,cpu=time.process_time()-cpu,peak_rss_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,checksum=checksum)))

if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("--mode",choices=["verify","native","dense","project"],default="verify")
    p.add_argument("--rows",type=int,default=32768)
    p.add_argument("--bins",type=int,default=12)
    p.add_argument("--impact",type=int,default=12)
    p.add_argument("--chunk",type=int,default=256)
    a=p.parse_args()
    if a.mode=="verify": verify()
    else: bench(a.mode,a.rows,a.bins,a.impact,a.chunk)
