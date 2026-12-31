"""Correct negative-control oracle: distinct assets can still reuse historical inputs."""
import json
from collections import defaultdict
from research_ideal_compact_incidence import run, fixture, MODES, check, SCENARIOS, YEARS
from research_phase5_integration import models
from research_ideal_consumer_lifetime import WithoutCustom, group
from physrisk.vulnerability_models.config_based_vuln_model_acute import ConfigBasedVulnerabilityModelAcute
from physrisk.utils.helpers import get_iterable

def oracle(n,layout,scenarios,years):
    aa=fixture(n,layout)
    sel,_=models(False);sel=WithoutCustom(sel)
    owners=defaultdict(set);logical=0
    for scenario in scenarios:
        for year in [-1] if scenario=="historical" else years:
            for a in aa:
                for m in sel.vuln_models_for(a):
                    if type(m) is not ConfigBasedVulnerabilityModelAcute:continue
                    for r in get_iterable(m.get_data_requests(a,scenario=scenario,year=year)):
                        k=(group(r),r.scenario,-1 if r.scenario=="historical" else r.year,r.latitude,r.longitude)
                        owners[k].add(a.id);logical+=1
    cross_asset=sum(len(v)>1 for v in owners.values())
    if layout=="unique":assert cross_asset==0
    return dict(logical_raw=logical,normalized_rows=len(owners),raw_reused=logical-len(owners),cross_asset_keys=cross_asset)

def verify():
    for layout in ("repeated","unique"):
        for scenarios,years,custom in [(SCENARIOS,YEARS,False),(["ssp585","ssp245","historical"],[2070,2040],False),(["ssp585"],[2050],False),(SCENARIOS,YEARS,True)]:
            a,ma=run(128,"native",layout,scenarios,years,custom);results=[ma]
            for mode in MODES[1:]:
                b,mb=run(128,mode,layout,scenarios,years,custom)
                mb["max_error"]=check(a,b,ma,mb);results.append(mb)
            expected=None
            if not custom:
                expected=oracle(128,layout,scenarios,years)
                assert results[-1]["cdf_rows"]>0 and results[-1]["deterministic_rows"]>0
                for k in ("logical_raw","normalized_rows","raw_reused"):
                    assert all(x.get(k,0)==expected[k] for x in results[1:]),(k,expected,results)
                assert len({x["native_response_objects"] for x in results[1:]})==1
                assert results[-1]["peak_group_memo"]<=results[-2]["peak_group_memo"]
            else:
                assert all(x["fallback"] and x["custom_calls"]==results[0]["custom_calls"]>0 for x in results)
            print("PARITY",json.dumps(dict(layout=layout,scenarios=scenarios,years=years,custom=custom,oracle=expected,results=results)),flush=True)
    print("VERIFY_PASS",flush=True)
if __name__=="__main__":verify()
