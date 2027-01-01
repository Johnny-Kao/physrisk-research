"""Phase 1/2: compare exact D tiled execution with bounded impact handoff."""
import argparse
from contextlib import contextmanager
import json
import statistics
import subprocess
import sys
import time

import numpy as np
from physrisk.kernel.assets import Asset
from physrisk.kernel.impact import AssetImpactResult, ImpactKey
from physrisk.kernel.impact_distrib import ImpactDistrib, EmptyImpactDistrib, EmptyReason, PlaceholderImpactDistrib, ImpactType
from physrisk.kernel.hazards import Wind, ChronicHeat
from physrisk.kernel import impact_aggregator as agg
from research_ideal_impact_store import ImpactStore, scoped_classification
import research_ideal_convergence as conv
from research_ideal_bounded_event import enable as tiled
from research_ideal_bounded_event_bench import digest
from research_ideal_portfolio_integration import compare, compare_quantity, Financials, DOWNTIME, insurance
from research_ideal_event_plan import STATS
from physrisk.kernel.financial_model import DefaultFinancialModel


@contextmanager
def enable_store(store):
    # Explicit research fixture opt-in. Native custom/full-detail calls stay native.
    Native = conv.MixedRisk
    class StoreRisk(Native):
        def _calculate_all_impacts(self, assets, prosp_scens, years, include_histo=False):
            if self.mode != "compact" or not self.allow_projection:
                return super()._calculate_all_impacts(assets, prosp_scens, years, include_histo)
            assert type(self._vulnerability_model_selector) is conv.MixedSelector
            start = time.process_time()
            scenarios = list(set(["historical"] + list(prosp_scens)) if include_histo else prosp_scens)
            result, stats = conv.compact_spatial_distribution(
                assets, self._hazard_model.model, self._vulnerability_model_selector,
                scenarios, years, True, result_factory=lambda: store)
            assert result is store and store.sealed
            self.stats = dict(stats)
            self.upstream_cpu = time.process_time()-start
            return store
    conv.MixedRisk = StoreRisk
    try:
        with scoped_classification():
            yield
    finally:
        conv.MixedRisk = Native


def exact_rows(a,b):
    assert list(a)==list(b)
    for k,x in a.items():
        y=b[k]
        assert len(x)==len(y)
        for u,v in zip(x,y):
            d,e=u.impact,v.impact
            assert type(d) is type(e)
            assert (u.vulnerability,u.event,u.hazard_data)==(None,None,None)
            assert (v.vulnerability,v.event,v.hazard_data)==(None,None,None)
            if type(d) is EmptyImpactDistrib:
                assert d.empty_reason==e.empty_reason
            elif type(d) is not PlaceholderImpactDistrib:
                assert (d.hazard_type,d.hazard_indicator_id,d.impact_type,tuple(d.path))==(e.hazard_type,e.hazard_indicator_id,e.impact_type,tuple(e.path))
                for x_,y_ in ((d.impact_bin_edges,e.impact_bin_edges),(d.probabilities,e.probabilities)):
                    assert x_.dtype==y_.dtype and x_.shape==y_.shape and x_.tobytes()==y_.tobytes()


def store_contracts():
    a=Asset(id="same",latitude=1.,longitude=1.)
    b=Asset(id="same",latitude=1.,longitude=1.)
    assert a is not b
    k1=ImpactKey(a,Wind,"ssp585",2050)
    k2=ImpactKey(b,Wind,"historical",None)
    k3=ImpactKey(a,ChronicHeat,"ssp585",2050)
    rows={
        k1:[AssetImpactResult(ImpactDistrib(Wind,np.array([-0.,.5,1.],dtype=">f4"),
              np.array([-0.,.5],dtype=">f4"),"wind",ImpactType.damage,["a","b"])),
              AssetImpactResult(EmptyImpactDistrib(EmptyReason.NO_DATA)),
              AssetImpactResult(ImpactDistrib(Wind,[0.,.5],[.5],"wind2",ImpactType.damage,["b"]))],
        k2:[AssetImpactResult(PlaceholderImpactDistrib())],
        k3:[AssetImpactResult(EmptyImpactDistrib(EmptyReason.EXCEPTION)),
              AssetImpactResult(EmptyImpactDistrib(EmptyReason.NO_VULNERABILITY))],
    }
    with ImpactStore() as s:
        for k,rr in rows.items():
            slot=s.setdefault(k,[])
            for _ in rr:slot.append(None)
        # Write deliberately out of discovery order, preserve per-key slot order.
        for k,rr in reversed(list(rows.items())):
            for i in reversed(range(len(rr))):s.groups[k][i]=rr[i].impact
        s.seal()
        exact_rows(rows,s)
        assert s.get(ImpactKey(b,ChronicHeat,"historical",None),[])==[]
        read0=s.reads
        assert [k for k,_ in s.scoped_items("ssp585",2050)]==[k1,k3]
        assert s.reads-read0==5
        # Duplicate acute damage is a native error, not silently combined.
        def error(x):
            try:agg._classify_impacts(x,"ssp585",2050)
            except NotImplementedError as e:return str(e)
            raise AssertionError("native duplicate contract not exercised")
        native_error=error(rows)
        with scoped_classification():assert error(s)==native_error
        print("STORE_CONTRACT",json.dumps(s.stats()),flush=True)
    assert s.closed
    try:s[k1]
    except RuntimeError:pass
    else:raise AssertionError("closed store still readable")
    try:
        with ImpactStore() as failed:raise ValueError("intentional")
    except ValueError:pass
    assert failed.closed


def smoke():
    store_contracts()
    aa=conv.build_assets(64)
    with tiled(17):a,ma=conv.run(aa,"compact",events=1001)
    with ImpactStore() as s, enable_store(s):
        with tiled(17):b,mb=conv.run(aa,"compact",events=1001);stats=STATS.copy()
        assert b[0] is s and stats["prepared"]==5 and not stats["fallback"]
        exact_rows(a[0],s)
        report=compare(a,b)
        assert digest(a)==digest(b)
        assert ma["chunk_gets"]==mb["chunk_gets"] and ma["unique_chunks"]==mb["unique_chunks"]
        fin=DefaultFinancialModel(Financials(),DOWNTIME)
        for ins in (None,insurance):
            for scenario,year in (("historical",None),("ssp585",2050)):
                kws=dict(n_events=1001,event_batch_sz=250,insurance_provider=ins,retain_event_values=True)
                with tiled(17):qa=agg.aggregate_impacts(a[0],fin,scenario,year,**kws)
                with tiled(17):qb=agg.aggregate_impacts(s,fin,scenario,year,**kws)
                assert list(qa)==list(qb)
                retained=0
                for k,u in qa.items():
                    v=qb[k];compare_quantity(u,v)
                    if u.values is not None:
                        assert u.values.dtype==v.values.dtype and u.values.tobytes()==v.values.tobytes()
                        retained+=1
                    for x,y in ((u.exceedance_curve.values,v.exceedance_curve.values),(u.exceedance_curve.probs,v.exceedance_curve.probs)):
                        assert x.dtype==y.dtype and x.tobytes()==y.tobytes()
                    np.testing.assert_array_equal(u.mean,v.mean)
                    np.testing.assert_array_equal(u.semi_standard_deviation,v.semi_standard_deviation)
                assert retained>0
                print("FULL_EVENT",json.dumps(dict(scenario=scenario,insured=ins is not None,quantities=len(qa),retained=retained)),flush=True)
        print("PARITY",json.dumps(dict(report=report,digest=digest(b),stats=s.stats())),flush=True)
    # No projection at all for an explicitly custom/detail consumer.
    a,ma=conv.run(aa,"full",custom=True,events=501)
    with ImpactStore() as s, enable_store(s):
        b,mb=conv.run(aa,"compact",custom=True,events=501)
        assert type(b[0]) is dict and not s.sealed and not s.bytes_written
        report=compare(a,b)
        counts,err=conv.details_compare(a[0],b[0],"details")
        assert mb["stats"]["fallback"] and mb["custom_calls"]==ma["custom_calls"]>0
        print("CUSTOM_FULL_FALLBACK",json.dumps(dict(report=report,calls=mb["custom_calls"],counts=counts,err=err)),flush=True)


def worker(n,events,mode):
    aa=conv.build_assets(n)
    with ImpactStore() as s:
        if mode=="spill":
            with enable_store(s), tiled(512):out,m=conv.run(aa,"compact",events=events)
            assert out[0] is s and s.sealed
        else:
            with tiled(512):out,m=conv.run(aa,"compact",events=events)
            assert type(out[0]) is dict
        stats=STATS.copy()
        assert stats["prepared"]==5 and not stats["fallback"]
        with open("/proc/self/status") as f:
            m["vm_hwm_kib"]=int(next(l for l in f if l.startswith("VmHWM:")).split()[1])
        m.update(mode=mode,digest=digest(out),store=s.stats(),simulation_cpu=stats["simulation_cpu"])
        print("WORKER",json.dumps(m),flush=True)


def bench(n,events,repeats):
    modes=("memory","spill")
    rows={m:[] for m in modes}
    for i in range(repeats):
        for mode in modes[i%2:]+modes[:i%2]:
            p=subprocess.run([sys.executable,__file__,"--worker",mode,"--n",str(n),"--events",str(events)],capture_output=True,text=True)
            if p.returncode:raise RuntimeError(p.stdout+p.stderr)
            line=next(l for l in p.stdout.splitlines() if l.startswith("WORKER "))
            print(line,flush=True);rows[mode].append(json.loads(line[7:]))
    for k in ("digest","chunk_gets","unique_chunks","impact_rows","measures","quantities"):
        assert len({r[k] for rr in rows.values() for r in rr})==1,k
    print("BENCH",json.dumps(dict(n=n,events=events,**{m:{k:statistics.median(r[k] for r in rr) for k in ("cpu","wall","impact_cpu","simulation_cpu","vm_hwm_kib")} for m,rr in rows.items()})),flush=True)


if __name__=="__main__":
    p=argparse.ArgumentParser()
    p.add_argument("--smoke",action="store_true")
    p.add_argument("--worker",choices=("memory","spill"))
    p.add_argument("--n",type=int,default=2048)
    p.add_argument("--events",type=int,default=1000)
    p.add_argument("--repeats",type=int,default=2)
    a=p.parse_args()
    if a.smoke:smoke()
    elif a.worker:worker(a.n,a.events,a.worker)
    else:bench(a.n,a.events,a.repeats)
