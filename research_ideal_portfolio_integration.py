"""Integration D: preserve distributions, pass actual native PortfolioRiskModel consumers.
Explicit fixture authorization only; production contracts and details unchanged.
"""
from array import array
from collections import Counter, defaultdict
import argparse, asyncio, json, resource, statistics, subprocess, sys, time
import numpy as np
from physrisk.kernel.assets import Asset
from physrisk.kernel.hazards import Wind, RiverineInundation, ChronicHeat
from physrisk.kernel.hazard_model import HazardDataFailedResponse
from physrisk.kernel.impact import ImpactKey, AssetImpactResult
from physrisk.kernel.impact_distrib import ImpactDistrib, EmptyImpactDistrib, EmptyReason
from physrisk.kernel.vulnerability_model import VulnerabilityModelAcuteBase
from physrisk.kernel.risk import PortfolioRiskModel, QuantityType
from physrisk.kernel.financial_model import DefaultFinancialModel
from physrisk.kernel.insurance_model import SectoralInsuranceData
from physrisk.kernel.impact_aggregator import aggregate_impacts
from physrisk.risk_models.portfolio_risk_model import CompanyRiskMeasureCalculator
from physrisk.risk_models.risk_models import RealEstateToyRiskMeasures
from physrisk.vulnerability_models.config_based_impact_curves import DowntimeConfigItem
from physrisk.vulnerability_models.config_based_vuln_model_acute import ConfigBasedVulnerabilityModelAcute
from physrisk.vulnerability_models.config_cdf_based_vuln_function import CDFBasedVulnerabilityFunction
from physrisk.utils.helpers import get_iterable
from research_ideal_compact_incidence import Descriptor, CompactPacked, fixture
from research_ideal_consumer_lifetime import PURE, group, CountingHazard
from research_ideal_packed_waves import waves
from research_ideal_direct_operators import prepare_raw
from research_typed_execution import weights, eligible, execute
from research_phase5_integration import models, data_fixture, make_hazard, SCENARIOS, YEARS
from research_spatial_sampling import chunks

def project_dist(model,asset,data):
    try:
        if any(isinstance(d,HazardDataFailedResponse) for d in data):
            return EmptyImpactDistrib(EmptyReason.NO_DATA)
        return model.get_impact_details(asset,data)[0] if isinstance(model,VulnerabilityModelAcuteBase) else model.get_impact(asset,data)
    except Exception:
        return EmptyImpactDistrib(EmptyReason.EXCEPTION)

def compact_distribution(assets,model,selector,scenarios,years,last,chunk=128):
    # Ordered output mapping is still required. Keep only numeric job and
    # incidence columns, plus output slot references; no persistent requests.
    start=time.process_time()
    model_assets=defaultdict(list)
    for ai,a in enumerate(assets):
        for m in selector.vuln_models_for(a):
            assert type(m) in PURE
            model_assets[m].append(ai)
    ms=list(model_assets);descs=[];gids={};deps=set()
    jm=array("I");ja=array("I");off=array("I",[0]);ig=array("I");ir=array("Q")
    slots=[];slot_ix=array("I");result={}
    for scenario in scenarios:
        for year in [-1] if scenario=="historical" else years:
            for mi,m in enumerate(ms):
                for ai in model_assets[m]:
                    a=assets[ai];rs=get_iterable(m.get_data_requests(a,scenario=scenario,year=year))
                    gs=set()
                    for r in rs:
                        g=group(r)
                        if g not in gids:gids[g]=len(descs);descs.append(Descriptor(g,r.hint))
                        gi=gids[g];ig.append(gi);ir.append(descs[gi].add(r));gs.add(gi)
                    deps.add(tuple(sorted(gs)))
                    jm.append(mi);ja.append(ai);off.append(len(ig))
                    k=ImpactKey(a,m.hazard_type,scenario,None if year==-1 else year)
                    slot=result.setdefault(k,[]);slots.append(slot);slot_ix.append(len(slot));slot.append(None)
    # Same group graph and group order as object-based scheduler.
    batches=waves(dict.fromkeys(range(len(descs))),[set(x) for x in deps],"packed_wave")
    schedule={g:i for i,b in enumerate(batches) for g in b}
    ready=[array("I") for b in batches]
    for j in range(len(jm)):
        gids_j={schedule[ig[k]] for k in range(off[j],off[j+1])};assert len(gids_j)<=1
        ready[next(iter(gids_j),0)].append(j)
    for d in descs:d.seal()
    plan_cpu=time.process_time()-start
    plan_bytes=sum(len(a)*a.itemsize for a in (jm,ja,off,ig,ir,slot_ix,*ready))
    plan_bytes+=sum(d.coords.nbytes for d in descs)
    stats=Counter();pending=defaultdict(list)
    def put(row,bins,prob):
        slot,ix,m,path,curve,e,p=row
        slot[ix]=ImpactDistrib(m.hazard_type,bins,prob,hazard_indicator_id=m.indicator_id,impact_type=m.impact_type,path=list(path))
    def flush():
        for rows in pending.values():
            curve=rows[0][4]
            if type(curve) is CDFBasedVulnerabilityFunction:
                # Keep native operation order, not mathematically equivalent reassociation.
                # Portfolio tail summaries have discrete branches sensitive to rounding.
                for row in rows:
                    e,p=row[-2:]
                    matrix=curve.prob_matrix_for_indicator_bins(e)
                    put(row,curve.impact,matrix.T@p)
                    stats["native_order_cells"]+=matrix.size
                stats["cdf_rows"]+=len(rows)
            else:
                for row in rows:
                    e,p=row[-2:];b=curve.get_impact(e.copy())
                    put(row,b,np.eye(len(p)).T@p)
                    stats["native_order_cells"]+=len(p)**2
                stats["deterministic_rows"]+=len(rows)
        pending.clear()

    peak_memo=0
    async def read(b,counts):
        packs={g:CompactPacked(model,descs[g],counts.get(g)) for g in b}
        await asyncio.gather(*(p.read() for p in packs.values()))
        return packs
    for i,b in enumerate(batches):
        counts={}
        if last:
            counts={g:Counter() for g in b}
            for j in ready[i]:
                if type(ms[jm[j]]) is ConfigBasedVulnerabilityModelAcute:
                    for k in range(off[j],off[j+1]):counts[ig[k]][ir[k]]+=1
        packs=asyncio.run(read(b,counts));n_pending=0
        for j in ready[i]:
            m=ms[jm[j]];a=assets[ja[j]];slot=slots[j];ix=slot_ix[j]
            edges=range(off[j],off[j+1])
            if type(m) is ConfigBasedVulnerabilityModelAcute:
                data=[packs[ig[k]].consume(ir[k]) for k in edges]
                if any(d is None for d in data):
                    slot[ix]=EmptyImpactDistrib(EmptyReason.NO_DATA);stats["missing_direct"]+=1;continue
                try:
                    prep=prepare_raw(m,a,data)
                    if prep is not None and eligible(*prep):
                        curve,e,p=prep
                        pending[(id(curve),len(p))].append((slot,ix,m,tuple(d.path for d in data),curve,e,p))
                        n_pending+=1
                        if n_pending>=chunk:flush();n_pending=0
                        continue
                except Exception:
                    stats["raw_prepare_fallback"]+=1
            dd=[packs[ig[k]].get_idx(ir[k]) for k in edges]
            stats["native_response_objects"]+=len(dd);stats["native_rows"]+=1
            slot[ix]=project_dist(m,a,dd)
        flush()
        for p in packs.values():
            peak_memo=max(peak_memo,p.stats.pop("peak_memo",0))
            stats.update(p.stats)
            if last:assert not p.remaining and not p.memo
        del packs,counts
    assert not pending and all(v is not None for xs in result.values() for v in xs)
    return result,dict(stats,peak_group_memo=peak_memo,plan_cpu=plan_cpu,incidence_and_coordinate_bytes=plan_bytes,
                       jobs=len(jm),edges=len(ig),distinct_samples=sum(len(d.coords) for d in descs))


class KnownSelector:
    def __init__(self,sel,custom):
        self.sel=sel
        self.replacement=ConfigBasedVulnerabilityModelAcute(hazard_class=custom.hazard_type,indicator_id=custom.indicator_id,
            impact_type=custom.impact_type,selector=custom.selector)
    def vuln_models_for(self,a):
        return [m if type(m) in PURE else self.replacement for m in self.sel.vuln_models_for(a)]

class ScopedScore(RealEstateToyRiskMeasures):
    # Restrict native score calculator to hazards actually supplied by fixture.
    def supported_hazards(self):return {Wind,RiverineInundation,ChronicHeat}

class Financials:
    def total_insurable_value(self,a,currency):return 100.+int(a.id)%17
    def revenue_attributable_to_asset(self,a,currency):return 200.+int(a.id)%23

def insurance(a,h,qt):
    return SectoralInsuranceData(0.6 if h is Wind else 0.35,0.03,0.7) if qt==QuantityType.DAMAGE else SectoralInsuranceData(0.2,0.02,0.5)

DOWNTIME=[DowntimeConfigItem(asset_class="Asset",asset_identifier="",points_x=[0.,.2,.5,1.],points_y=[0.,.02,.5,.52])]

class IntegratedRisk(PortfolioRiskModel):
    def __init__(self,*args,mode,allow_projection,**kw):
        super().__init__(*args,**kw);self.mode=mode;self.allow_projection=allow_projection;self.stats={};self.upstream_cpu=0.
    def _calculate_all_impacts(self,assets,prosp_scens,years,include_histo=False):
        t=time.process_time()
        if self.mode=="full" or not self.allow_projection:
            out=super()._calculate_all_impacts(assets,prosp_scens,years,include_histo)
            self.stats={"native_details":True,"fallback":not self.allow_projection}
        else:
            assert type(self._vulnerability_model_selector) is KnownSelector
            scenarios=list(set(["historical"]+list(prosp_scens)) if include_histo else prosp_scens)
            if self.mode=="native":
                vals,stats=execute(assets,self._hazard_model,self._vulnerability_model_selector,
                                     scenarios,years,"native_distribution",128)
            else:
                vals,stats=compact_distribution(assets,self._hazard_model.model,self._vulnerability_model_selector,
                                                scenarios,years,True)
            self.stats=dict(stats)
            out={k:[AssetImpactResult(v) for v in rows] for k,rows in vals.items()}
        self.upstream_cpu=time.process_time()-t
        return out

def build_assets(n,layout):
    aa=fixture(n,layout)
    for a in aa:a.aggregation_id="region-"+str(int(a.id)%3)
    return aa

def run(aa,mode,custom=False,events=2000):
    resources,entries=data_fixture();h,store=make_hazard(entries,resources,"native")
    selector,c=models(False)
    if not custom:selector=KnownSelector(selector,c)
    company=CompanyRiskMeasureCalculator(n_events=events,event_batch_sz=250,insurance_provider=insurance,downtime_config=DOWNTIME)
    risk=IntegratedRisk(CountingHazard(h.model),selector,{Asset:ScopedScore()},company,mode=mode,allow_projection=not custom)
    t=time.process_time();wall=time.perf_counter()
    out=risk.calculate_risk_measures(aa,SCENARIOS,YEARS,Financials(),include_mitigated=True)
    met=dict(cpu=time.process_time()-t,wall=time.perf_counter()-wall,impact_cpu=risk.upstream_cpu,
             rss_kib=resource.getrusage(resource.RUSAGE_SELF).ru_maxrss,mode=mode,n=len(aa),custom_calls=c.details_calls,
             **chunks(store),stats=risk.stats)
    met.update(impact_rows=sum(len(v) for v in out[0].values()),measures=len(out[1]),quantities=sum(len(v) for v in out[2].values()))
    return out,met

def close(a,b):
    np.testing.assert_allclose(a,b,rtol=1e-10,atol=2e-12,equal_nan=True)

def compare_quantity(a,b):
    assert (a.values is None)==(b.values is None)
    if a.values is not None:close(a.values,b.values)
    close(a.exceedance_curve.values,b.exceedance_curve.values)
    close(a.exceedance_curve.probs,b.exceedance_curve.probs)
    close(a.mean,b.mean);close(a.semi_standard_deviation,b.semi_standard_deviation)
    assert a.semi_standard_deviation_approximate==b.semi_standard_deviation_approximate

def compare(a,b):
    x,m,q=a;y,n,r=b
    assert list(x)==list(y)
    count=Counter();err=0.
    for k,rows in x.items():
        assert len(rows)==len(y[k])
        for u,v in zip(rows,y[k]):
            d,e=u.impact,v.impact
            assert type(d)==type(e)
            if isinstance(d,EmptyImpactDistrib):
                assert d.empty_reason==e.empty_reason;count["missing"]+=1;continue
            assert (d.hazard_type,d.hazard_indicator_id,d.impact_type,tuple(d.path))==(e.hazard_type,e.hazard_indicator_id,e.impact_type,tuple(e.path))
            np.testing.assert_array_equal(d.impact_bin_edges,e.impact_bin_edges)
            np.testing.assert_array_equal(d.probabilities,e.probabilities)
            np.testing.assert_array_equal(d.probabilities>0,e.probabilities>0)
            err=max(err,float(np.max(np.abs(d.probabilities-e.probabilities))))
            count["valid"]+=1
    assert set(m)==set(n) and set(q)==set(r)
    for k in m:
        u,v=m[k],n[k];assert u.score==v.score and u.definition==v.definition
        close(u.measure_0,v.measure_0)
        assert (u.measure_1 is None)==(v.measure_1 is None)
        if u.measure_1 is not None:close(u.measure_1,v.measure_1)
    for k in q:
        assert set(q[k])==set(r[k])
        for key,v in q[k].items():compare_quantity(v,r[k][key])
    return dict(count,max_probability_error=err)

def verify():
    for layout,custom in [("repeated",False),("unique",False),("unique",True)]:
        aa=build_assets(64,layout);a,ma=run(aa,"full",custom)
        for mode in ("native","compact"):
            b,mb=run(aa,mode,custom);report=compare(a,b)
            assert ma["chunk_gets"]==mb["chunk_gets"]
            assert ma["unique_chunks"]==mb["unique_chunks"]
            if custom:assert mb["stats"]["fallback"] and mb["custom_calls"]==ma["custom_calls"]>0
            elif mode=="compact":assert mb["stats"]["cdf_rows"] and mb["stats"]["deterministic_rows"] and mb["stats"]["missing_direct"]
            print("PARITY",json.dumps(dict(layout=layout,custom=custom,report=report,baseline=ma,actual=mb)),flush=True)
            # Independent check full retained per-event losses in addition to native Company tail score.
            if mode=="compact" and not custom:
                financial=DefaultFinancialModel(Financials(),DOWNTIME)
                q=aggregate_impacts(a[0],financial,"ssp585",2050,n_events=2000,event_batch_sz=250,insurance_provider=insurance,retain_event_values=True)
                r=aggregate_impacts(b[0],financial,"ssp585",2050,n_events=2000,event_batch_sz=250,insurance_provider=insurance,retain_event_values=True)
                assert set(q)==set(r) and any(v.values is not None and v.values.ndim==1 for v in q.values())
                for key,v in q.items():compare_quantity(v,r[key])
                print("FULL_EVENT_PARITY",json.dumps(dict(layout=layout,quantities=len(q))),flush=True)

MODES=("full","native","compact")
def bench(n,layout):
    # Fresh-process benchmark plus same-process full-output parity at scale.
    aa=build_assets(n,layout);baseline,base_stats=run(aa,"full")
    for mode in ("native","compact"):
        candidate,candidate_stats=run(aa,mode)
        report=compare(baseline,candidate)
        assert base_stats["chunk_gets"]==candidate_stats["chunk_gets"]
        print("SCALE_PARITY",json.dumps(dict(n=n,layout=layout,mode=mode,report=report)),flush=True)
        del candidate
    del baseline,aa
    rows={m:[] for m in MODES}
    for i in range(3):
        for m in MODES[i:]+MODES[:i]:
            p=subprocess.run([sys.executable,__file__,"--one",m,"--n",str(n),"--layout",layout],capture_output=True,text=True)
            if p.returncode:raise RuntimeError(p.stdout+p.stderr)
            rows[m].append(json.loads(p.stdout.strip().splitlines()[-1]))
    for k in ("chunk_gets","unique_chunks","impact_rows","measures","quantities"):
        assert len({r[k] for rr in rows.values() for r in rr})==1
    print("BENCH",json.dumps(dict(n=n,layout=layout,**{m:dict(**{k:statistics.median(r[k] for r in rr) for k in ("cpu","wall","impact_cpu","rss_kib","chunk_gets","impact_rows","measures","quantities")},trials=rr) for m,rr in rows.items()})),flush=True)

if __name__=="__main__":
    p=argparse.ArgumentParser();p.add_argument("--one",choices=MODES);p.add_argument("--n",type=int,default=256);p.add_argument("--layout",choices=("repeated","unique"),default="unique");p.add_argument("--bench",action="store_true")
    a=p.parse_args()
    if a.one:
        _,m=run(build_assets(a.n,a.layout),a.one)
        print(json.dumps(m),flush=True)
    elif a.bench:bench(a.n,a.layout)
    else:verify()
