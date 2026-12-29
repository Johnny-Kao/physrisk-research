"""T1 decision probes against exact #663; not a production patch."""
import argparse
import gc
import json
import os
from pathlib import Path
import resource
import statistics
import subprocess
import sys
import time
from unittest.mock import patch

sys.path.insert(0, str(Path.cwd()))
import numpy as np

MODES = ("V1", "V2", "V3", "V4", "V5", "V6")

def v1(mode):
    # Same finite rectangular per-asset probability matrices; exclude construction from timed kernel.
    rng = np.random.default_rng(113)
    matrices = rng.random((4096, 32, 24))
    matrices /= matrices.sum(axis=2, keepdims=True)
    probs = rng.random((4096, 32))
    probs /= probs.sum(axis=1, keepdims=True)
    def run():
        if mode == "baseline":
            return np.stack([m.T @ p for m, p in zip(matrices, probs)])
        return (matrices.transpose(0, 2, 1) @ probs[..., None])[..., 0]
    return run

def v2(mode):
    # Exact identity construction, copy, and multiplication used by deterministic model.
    # Candidate only models no-details path with finite input; no production API changes.
    rng = np.random.default_rng(114)
    # Import the same dependencies before starting either timed variant.
    from physrisk.kernel.vulnerability_distrib import VulnerabilityDistrib
    from physrisk.kernel.hazards import RiverineInundation
    probs = rng.random((12000, 50))
    probs /= probs.sum(axis=1, keepdims=True)
    def run():
        if mode == "baseline":
            edges = np.arange(51.)
            details = [VulnerabilityDistrib(RiverineInundation, edges, edges, np.eye(50), "test")
                       for _ in range(len(probs))]
            out = np.stack([d.prob_matrix.T @ p for d, p in zip(details, probs)])
            # Keep the original detail lifetime through the operation.
            return out
        assert np.isfinite(probs).all()
        return probs.copy()
    return run

def v3(mode):
    # Native aggregate_impacts, exact public portfolio output; only opt-in no-drilldown probe.
    from physrisk.kernel import impact_aggregator as ia
    from physrisk.kernel.assets import Asset
    from physrisk.kernel.hazards import RiverineInundation, ChronicHeat
    from physrisk.kernel.impact import ImpactKey, AssetImpactResult
    from physrisk.kernel.impact_distrib import ImpactDistrib, ImpactType
    from physrisk.kernel.financial_model import DefaultFinancialModel
    from physrisk.kernel.insurance_model import SectoralInsuranceData
    from tests.risk_models.test_portfolio_models import TestFinancialDataProvider
    from physrisk.kernel.risk import QuantityType, RiskQuantityKey
    from physrisk.risk_models.portfolio_risk_model import CompanyRiskMeasureCalculator
    impacts = {}
    for i in range(1600):
        a = Asset(id=f"a{i:06}", latitude=0., longitude=0., aggregation_id=str(i % 64))
        active = i % 10 == 0
        impacts[ImpactKey(a, RiverineInundation, "ssp585", 2050)] = [
            AssetImpactResult(impact=ImpactDistrib(
                RiverineInundation, np.array([0., .2]) if active else np.array([0., 0.]),
                np.array([.4]) if active else np.array([0.]), ""))]
        if i % 5 == 0:
            impacts[ImpactKey(a, ChronicHeat, "ssp585", 2050)] = [
                AssetImpactResult(impact=ImpactDistrib(ChronicHeat, np.array([.02,.02]),
                   np.array([1.]), "", impact_type=ImpactType.disruption))]
    fm = DefaultFinancialModel(data_provider=TestFinancialDataProvider(), downtime_config=[])
    def insurance(asset, hazard, quantity):
        return SectoralInsuranceData(uptake=.5, deductable=.05, limit=.7)
    def run():
        if mode == "baseline":
            d = ia.aggregate_impacts(impacts, fm, "ssp585", 2050, n_events=2048,
                                     event_batch_sz=256, insurance_provider=insurance)
            assert any(k.asset is not None for k in d)
        else:
            with patch.object(ia, "_asset_level_drilldown", return_value={}):
                d = ia.aggregate_impacts(impacts, fm, "ssp585", 2050, n_events=2048,
                                         event_batch_sz=256, insurance_provider=insurance)
            assert not any(k.asset is not None for k in d)
        # Scores use joint aligned event arrays; then retain public summary only.
        scores = []
        for g in sorted({k.aggregation_id for k in d if k.asset is None and k.hazard_type is None}):
            for mitigated in (False, True):
                vals = [d[RiskQuantityKey(quantity=q, aggregation_id=g, mitigated=mitigated)].values
                        for q in (QuantityType.DAMAGE, QuantityType.REVENUE_LOSS, QuantityType.COSTS_INCREASE)]
                scores.append(CompanyRiskMeasureCalculator.calculate_scores(*vals))
        stats = []
        for k, q in sorted(((k,q) for k,q in d.items() if k.asset is None), key=lambda kv: str(kv[0])):
            # Preserve values and summaries in comparison, even though the API would discard values.
            stats.append((str(k), np.asarray(q.values) if q.values is not None else None,
                          q.exceedance_curve.probs, q.exceedance_curve.values,
                          q.mean, q.semi_standard_deviation))
        return (scores, stats)
    return run

def v4(mode):
    # Controlled common arithmetic kernel; pre-sampled matched loss/insurance masks.
    # Same group order; cap after gross/net conversion. No callback or RNG redesign.
    rng = np.random.default_rng(115)
    n, e, g = 2400, 768, 100
    f = rng.random((n,e)) * .2
    d = rng.random((n,e)) * .1
    tiv = rng.uniform(1.,100.,n)
    rev = rng.uniform(1.,100.,n)
    mask = rng.random((2,n,e)) < .5
    group = np.arange(n) % g
    cap = np.stack([tiv, rev], axis=-1)
    cap[0,0] = 0.0
    cap[1,1] = -1.0
    def run():
        out = np.zeros((2,2,g,e))
        if mode == "baseline":
            for i in range(n):
                vals = np.stack([f[i]*tiv[i], d[i]*rev[i]])
                insured_value = np.array([tiv[i],rev[i]])[:,None]
                net = vals - np.minimum(np.maximum(mask[:,i,:]*vals-insured_value*.05,0),insured_value*.7)
                out[0,:,group[i]] += np.minimum(vals,cap[i,:,None])
                out[1,:,group[i]] += np.minimum(net,cap[i,:,None])
        else:
            # Asset-blocked to bound working memory, preserve per-group addition order.
            for i in range(0,n,128):
                j = min(i+128,n)
                value = np.stack([tiv[i:j], rev[i:j]])[...,None]
                vals = np.stack([f[i:j],d[i:j]]) * value
                net = vals - np.minimum(np.maximum(mask[:,i:j,:]*vals-value*.05,0),value*.7)
                for k, x in enumerate((vals,net)):
                    capped = np.minimum(x, cap[i:j].T[...,None])
                    for q in range(2):
                        np.add.at(out[k,q],group[i:j],capped[q])
        return out
    return run

def v5(mode):
    # Shared-grid ExceedanceCurve; no #651 chronic-heat/CDF edits.
    from physrisk.kernel.curve import ExceedanceCurve
    rng = np.random.default_rng(116)
    u = rng.random((4096,512))
    u[0,:4] = [0., .6, .99, 1.]
    curve = ExceedanceCurve(np.array([.4,.1,.01,0.]), np.array([0.,.1,.3,.8]))
    def run():
        if mode == "baseline":
            return np.stack([curve.get_samples(row) for row in u])
        return curve.get_samples(u)
    return run

def v6(mode):
    # Identical seeded per-group event arrays; simulate lifetime only, not global RNG scheduling.
    # Retain exact quantile statistics and reduce after each group instead of all groups.
    def events(g):
        rng = np.random.default_rng(9000+g)
        return rng.random((3,50000)) * rng.integers(0,2,(3,50000))
    def stats(v):
        mean = v.mean(axis=1)
        return np.concatenate([mean, np.quantile(v,[.9,.99,.999],axis=1).ravel(),
             np.sqrt(np.mean(np.maximum(v-mean[:,None],0)**2,axis=1))])
    def run():
        if mode == "baseline":
            buffers = [events(g) for g in range(256)]
            return np.stack([stats(v) for v in buffers])
        return np.stack([stats(events(g)) for g in range(256)])
    return run

FACTORIES = dict(zip(MODES,(v1,v2,v3,v4,v5,v6)))

def compare(a,b):
    if isinstance(a,(list,tuple)):
        assert isinstance(b,(list,tuple)) and len(a)==len(b)
        return max((compare(x,y) for x,y in zip(a,b)),default=0.)
    if a is None or isinstance(a,str):
        assert a==b
        return 0.
    x,y = np.asarray(a),np.asarray(b)
    assert x.shape==y.shape, (x.shape,y.shape)
    np.testing.assert_allclose(x,y,rtol=1e-12,atol=1e-13,equal_nan=True)
    finite=np.isfinite(x)&np.isfinite(y)
    return float(np.max(np.abs(x[finite]-y[finite]), initial=0.))

def run_one(candidate,mode):
    run = FACTORIES[candidate](mode)
    gc.collect()
    cpu = time.process_time()
    start = time.perf_counter()
    out = run()
    elapsed = time.perf_counter()-start
    cpu = time.process_time()-cpu
    # Keep output alive at measurement point.
    assert out is not None
    # Linux VmHWM belongs to this exec image; ru_maxrss can inherit parent's peak.
    hwm = next(int(line.split()[1]) for line in Path("/proc/self/status").read_text().splitlines()
               if line.startswith("VmHWM:"))
    return {"wall_s":elapsed,"cpu_s":cpu,"peak_rss_kib":hwm,
            "ru_maxrss_kib_diagnostic":resource.getrusage(resource.RUSAGE_SELF).ru_maxrss}

def run_probe(candidate,outdir):
    # Measure before allocating the large correctness-check workloads in this parent.
    runs={"baseline":[],"candidate":[]}
    for mode in ("baseline","candidate","candidate","baseline","baseline","candidate"):
        cmd=[sys.executable,__file__,"--candidate",candidate,"--measure",mode]
        proc=subprocess.run(cmd,check=True,capture_output=True,text=True)
        marker=next(x for x in proc.stdout.splitlines() if x.startswith("MEASURE "))
        runs[mode].append(json.loads(marker[8:]))
    a=FACTORIES[candidate]("baseline")()
    b=FACTORIES[candidate]("candidate")()
    max_abs=compare(a,b)
    del a,b
    gc.collect()
    med={k:{x:statistics.median(t[x] for t in v) for x in v[0]} for k,v in runs.items()}
    report={"candidate":candidate,"equivalence":"PASS (rtol=1e-12, atol=1e-13)",
            "max_abs_diff":max_abs,"runs":runs,"median":med,
            "wall_speedup":med["baseline"]["wall_s"]/med["candidate"]["wall_s"],
            "cpu_speedup":med["baseline"]["cpu_s"]/med["candidate"]["cpu_s"],
            "rss_change_pct":100*(med["candidate"]["peak_rss_kib"]/med["baseline"]["peak_rss_kib"]-1)}
    print("RESULT "+json.dumps(report),flush=True)
    outdir.mkdir(parents=True,exist_ok=True)
    (outdir/(candidate+".json")).write_text(json.dumps(report,indent=2)+"\n")

if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("--candidate",choices=MODES,required=True)
    p.add_argument("--measure",choices=("baseline","candidate"))
    p.add_argument("--out",type=Path,default=Path("evidence"))
    args=p.parse_args()
    if args.measure:
        print("MEASURE "+json.dumps(run_one(args.candidate,args.measure)))
    else:
        run_probe(args.candidate,args.out)
