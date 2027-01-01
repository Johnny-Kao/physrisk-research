"""Apply research overlay to an exact native checkout; fail on source drift."""
from pathlib import Path
import hashlib, shutil, subprocess, sys
root=Path(sys.argv[1]);research=Path(__file__).parent
assert subprocess.check_output(["git","-C",str(root),"rev-parse","HEAD"],text=True).strip()=="ae20391976acc80ff358078a0bc5525e9b42ab8e"
def change(path,edits):
    p=root/path;s=p.read_text()
    for old,new in edits:
        assert s.count(old)==1,(path,old,s.count(old))
        s=s.replace(old,new,1)
    p.write_text(s)
shutil.copyfile(research/"research_d2_native_kernel.py",root/"src/physrisk/kernel/d2_execution.py")
change("src/physrisk/kernel/impact_aggregator.py",[
("from physrisk.kernel.event_stores import EventStore, FullStore, TailStore, tail_size","from physrisk.kernel.event_stores import EventStore, FullStore, TailStore, tail_size\nfrom physrisk.kernel.d2_execution import (active_execution, bounded_simulation, insurance_randoms, severity_tiles)"),
("def _run_simulation(","@bounded_simulation\ndef _run_simulation("),
("    all_aggs = [gross_aggs] + ([net_aggs] if net_aggs is not None else [])","    all_aggs = [gross_aggs] + ([net_aggs] if net_aggs is not None else [])\n    execution = active_execution()\n    if execution is not None:\n        for aggs in all_aggs:\n            execution.attach(aggs.asset_batch)"),
("""        for (
            hazard_type,
            inv_severities,
        ) in severity_provider.next_inv_severities_in_batch(
            event_end - event_start, generator
        ):""","""        for hazard_type, row_offset, inv_severities in severity_tiles(
            severity_provider, event_end - event_start, generator,
            UncorrelatedEventSeverityProvider
        ):"""),
("                for asset_idx in sz_to_assets[sz_idx]:","                for asset_idx in sz_to_assets[row_offset + sz_idx]:"),
("""        randoms = generator.random(
            size=(len(self._all_acute_impacted_assets), n_events),
            dtype=np.float32,
        )""","""        randoms = insurance_randoms(
            generator, len(self._all_acute_impacted_assets), n_events
        )""")
])
change("src/physrisk/kernel/risk.py",[
("from physrisk.kernel.curve import ExceedanceCurve","from physrisk.kernel.curve import ExceedanceCurve\nfrom physrisk.kernel.d2_execution import native_portfolio_entry"),
("""    def calculate_risk_measures(
        self,
        assets: Sequence[Asset],
        scenarios: Sequence[str],
        years: Sequence[int],
        financial_data_provider: FinancialDataProvider = EqualDistributionFinancialDataProvider(),""",
"""    @native_portfolio_entry
    def calculate_risk_measures(
        self,
        assets: Sequence[Asset],
        scenarios: Sequence[str],
        years: Sequence[int],
        financial_data_provider: FinancialDataProvider = EqualDistributionFinancialDataProvider(),""")
])
change("src/physrisk/risk_models/portfolio_risk_model.py",[
("from physrisk.kernel.event_stores import TailStore, tail_size","from physrisk.kernel.event_stores import TailStore, tail_size\nfrom physrisk.kernel.d2_execution import new_quantity_output"),
("""        all_portfolio_quantities: dict[
            tuple[str, int | None], dict[RiskQuantityKey, Quantity]
        ] = {}""","        all_portfolio_quantities = new_quantity_output()")
])
print("D2_NATIVE_OVERLAY_APPLIED",flush=True)
subprocess.run(["git","-C",str(root),"diff","--stat"],check=True)
