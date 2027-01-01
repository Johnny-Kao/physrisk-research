# D2 native pipeline integration — 2027-01-01

Status: Research only; running, not yet validated. Pinned upstream ae20391976acc80ff358078a0bc5525e9b42ab8e; research parent 8d249bf0ad3a799655356f078c12d9e49623f1c2. Native overlay commit 202b475d40ed95db1619c1865dd84f86ca04435c; hard-cap commit 57db9ae5e0fa1bedc8a91822dc53f50aa1bdccb8.

## Why this branch
Prior D2 fixture path proved output projection and 768 MiB completion, but all 21 upstream event execution calls fell back. This experiment modifies the pinned native source only in the Research runner checkout, removes fixture-type gating from bounded event execution, and keeps native callback and reduction order. It is an alternative native-order bounded event backend, not proof that the old matrix fast path is general.

- `research_d2_native_kernel.py`: LRU bounded per-asset batch rows with temporary-file spill, block severity RNG and insurance RNG spooling, native-order calculations; default public dict output unchanged. Explicit opt-in scope SQLite sink for native Quantity objects only. Full impact details and measures retained. No assertion of arbitrary custom severity provider support or budget-adaptive execution.
- `research_d2_native_patch.py`: exact source anchors at native `impact_aggregator._run_simulation`, `risk.PortfolioRiskModel.calculate_risk_measures`, `portfolio_risk_model.CompanyRiskMeasureCalculator.calculate_risk_measures`. Native spatial/temporal/impact pipeline unchanged.
- `research_d2_native_suite.py`: actual native event/portfolio counts and spill required, no change to upstream tests, no coverage threshold lowering.
- `research_d2_native_bench.py`: actual native PortfolioRiskModel and native Zarr fixture, 64/1001 parity and 8192/1000 resource probe; native, bounded and opt-in scope sink; exact digest of requested quantities and independent detail digest, counts and I/O; fresh processes.
- `research_d2_native_cap.sh`: hard cgroup memory.max 2048/768 MiB, swap off, same full output and native entry; logs memory.peak, OOM, CPU, I/O, RSS. Baseline OOM allowed only with kernel evidence at 768. D2 success required; if neither mode meets cap, report failure without changing output contract.

## CI
- [Native suite and uncapped resource comparison](https://github.com/Johnny-Kao/physrisk-research/actions/runs/53118572996): reference suite step passed, native patch applied, actual D2 tests and resource comparison in progress at checkpoint. Python 3.12 initial research validation, not full Python matrix.
- [Hard memory caps](https://github.com/Johnny-Kao/physrisk-research/actions/runs/53118867173): 2048/768 MiB jobs in progress.

## Remaining
Read all CI results, verify actual route counts, exact output parity and cgroup metrics across caps. Diagnose any contract or fixture failure, preserve evidence. If necessary test other Python versions after initial integration. The 50% target for the complete native pipeline remains unproven; native detail retention may dominate. No staging/upstream/C3/M5 changes.
