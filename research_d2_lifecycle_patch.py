"""Apply prior native overlay, then exact lifecycle anchors on the same pinned checkout."""
import sys,subprocess,shutil
from pathlib import Path
root=Path(sys.argv[1]);research=Path(__file__).parent
if "--already-applied" not in sys.argv:subprocess.run([sys.executable,str(research/"research_d2_native_patch.py"),str(root)],check=True)
shutil.copyfile(research/"research_d2_snapshot.py",root/"src/physrisk/kernel/d2_snapshot.py")
def change(path,edits):
    p=root/path;s=p.read_text()
    for old,new in edits:
        assert s.count(old)==1,(path,old,s.count(old))
        s=s.replace(old,new,1)
    p.write_text(s)
change("src/physrisk/kernel/impact.py",[
("from physrisk.kernel.assets import Asset","from physrisk.kernel.assets import Asset\nfrom physrisk.kernel.d2_snapshot import new_impacts, append_impact, snapshot_active, phase, prepare_liveness, release_liveness"),
("    results: dict[ImpactKey, list[AssetImpactResult]] = {}","    results = new_impacts()"),
("        hazard_model, model_assets, scenarios, years\n    )","        hazard_model, model_assets, scenarios, years\n    )\n    phase('hazard_download_complete')\n    responses,liveness=prepare_liveness(scen_year_asset_requests,responses,scenarios,years)\n    visit=0\n    phase('hazard_liveness_prepared')"),
("""                    results.setdefault(
                        ImpactKey(
                            asset=asset,
                            hazard_type=model.hazard_type,
                            scenario=scenario,
                            key_year=None if year == -1 else year,
                        ),
                        [],
                    )""","""                    if not snapshot_active():
                        results.setdefault(
                            ImpactKey(asset=asset,hazard_type=model.hazard_type,scenario=scenario,key_year=None if year == -1 else year),[]
                        )"""),
("                        results[impact_key].append(asset_impact_result)\n    return results","                        append_impact(results,impact_key,asset_impact_result)\n            release_liveness(scen_year_asset_requests,responses,liveness,ScenarioYear(scenario,year),visit)\n            visit+=1\n            del asset_requests\n            phase('impact_scope_complete:'+scenario+':'+str(year))\n    phase('all_impacts_complete')\n    return results")
])
change("src/physrisk/kernel/risk.py",[
("from physrisk.kernel.d2_execution import native_portfolio_entry","from physrisk.kernel.d2_execution import native_portfolio_entry\nfrom physrisk.kernel.d2_snapshot import new_measures, merge_measures, ensure_supported, phase"),
("""        impacts = self._calculate_all_impacts(
            assets, scenarios, years, include_histo=True
        )
        measures: dict[MeasureKey, Measure] = {}
        aggregated_measures: dict[MeasureKey, Measure] = {}""","""        ensure_supported(self)
        phase('portfolio_start')
        impacts = self._calculate_all_impacts(
            assets, scenarios, years, include_histo=True
        )
        phase('impact_handoff')
        measures = new_measures()
        aggregated_measures = new_measures()"""),
("""            aggregated_measures.update(
                measure_calc.aggregate_risk_measures(measures, assets, scenarios, years)
            )

        # calculate portfolio measures""","""            merge_measures(aggregated_measures,
                measure_calc.aggregate_risk_measures(measures, assets, scenarios, years)
            )
        del measures
        phase('asset_measures_complete')

        # calculate portfolio measures"""),
("        aggregated_measures.update(portfolio_measures)\n        return impacts, aggregated_measures, portfolio_quantities","        aggregated_measures.update(portfolio_measures)\n        phase('portfolio_complete')\n        return impacts, aggregated_measures, portfolio_quantities")
])
change("src/physrisk/kernel/impact_aggregator.py",[
("from physrisk.kernel.d2_execution import (active_execution, bounded_simulation, insurance_randoms, severity_tiles)","from physrisk.kernel.d2_execution import (active_execution, bounded_simulation, insurance_randoms, severity_tiles)\nfrom physrisk.kernel.d2_snapshot import scoped_impacts, snapshot_active, phase"),
("""    for ik, airs in impacts.items():
        if ik.scenario != scenario or ik.key_year != key_year:""","""    for ik, airs in scoped_impacts(impacts,scenario,key_year):
        if ik.scenario != scenario or ik.key_year != key_year:"""),
("""        for aggs in all_aggs:
            execution.attach(aggs.asset_batch)""","""        for aggs in all_aggs:
            cache_rows = None
            if snapshot_active():
                # Bound float64 row payload across gross/net; event RNG tile width stays 512.
                budget = int(__import__('os').environ.get('PHYSRISK_D2_SNAPSHOT_EVENT_CACHE_MIB','64')) * 2**20
                cache_rows = max(1,min(2*len(inputs.all_acute_impacted_assets),budget//(len(all_aggs)*max(1,event_batch_sz)*8)))
            execution.attach(aggs.asset_batch,cache_rows=cache_rows)
    phase('event_scope_start')"""),
("    return all_results, measures\n","    phase('event_scope_complete')\n    return all_results, measures\n")
])
change("src/physrisk/kernel/d2_execution.py",[
("    def attach(self,aggregator):","    def attach(self,aggregator,cache_rows=None):"),
("batch=BoundedRows(self.width);self.batches.append(batch)","batch=BoundedRows(self.width if cache_rows is None else cache_rows);self.batches.append(batch)"),
("        self.insurance=RandomRows(generator,rows,n,self.width)\n        return self.insurance","        from physrisk.kernel.d2_snapshot import snapshot_active\n        if snapshot_active() and rows*n*4<=8*2**20:\n            STATS['insurance_ram_bytes']=max(STATS['insurance_ram_bytes'],rows*n*4)\n            return generator.random((rows,n),dtype=np.float32)\n        self.insurance=RandomRows(generator,rows,n,self.width)\n        return self.insurance")
])
change("src/physrisk/risk_models/portfolio_risk_model.py",[
("""        impacts_by_year_scen: dict[tuple[str, int | None], list[MeasureKey]] = (
            defaultdict(list)
        )
        for mk in asset_level_measures:
            impacts_by_year_scen[(mk.scenario, mk.year)].append(mk)""","""        # Only scope keys are consumed below, not the per-scope lists.
        impacts_by_year_scen = dict.fromkeys((mk.scenario,mk.year) for mk in asset_level_measures)"""),
("        return measures, all_portfolio_quantities","            del portfolio_quantities, scores\n        return measures, all_portfolio_quantities")
])
print("D2_LIFECYCLE_OVERLAY_APPLIED",flush=True)
