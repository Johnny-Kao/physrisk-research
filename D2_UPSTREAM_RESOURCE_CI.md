# D2 — upstream suite and hard memory budgets

Research only. D2 = memory-bounded pipeline plus impact and result lifecycle. Parent c46800e3ab3ec11ce5bf10628d8b306666040960. Latest upstream ae20391976acc80ff358078a0bc5525e9b42ab8e pinned; change from prior baseline e518908583dea7bf863e8d072ae8bb0fc5e92288 includes type annotation modernization; research adapter recognizes both exact native declaration spellings, otherwise fails closed. No source change in upstream, C3 or Staging.

Previous mixed 8192/1000 result now verified [CI 53110715370](https://github.com/Johnny-Kao/physrisk-research/actions/runs/53110715370) 3/3 SUCCESS: corrected Union native full HWM 1135060 KiB / D native-event 836484 / D spill 696224 / D2 529144 (-53.38% vs corrected native). CPU 65.206874 / 64.398588 / 58.476837 / 74.030357 s. Two fresh workers per mode; equal digest 3721cdda15e77cc1081c157c5a84334b939d42d0f9a1251426c35719685a2ab5, counts 163840/122910/252568, 828 GETs. Corrected mixed reference is not unmodified upstream; point reference previous CI 53111182431 -57.42%.

## Design and gates
- Complete checked-in upstream pytest suite, native reference versus existing fail-closed D2 tiled event hook, Python 3.11–3.14, locked dependencies, same test files and outcomes, coverage reported. Existing research event optimization is gated to known fixture financials; native tests may fall back, report route counts; not a production D2 port. Explicit D2 smoke exercises full known-fixture output projections, exact typed order and native reference; no claim that upstream public API returns a disk mapping. Upstream official audit/SBOM/publish checks are not part of this research validation.
- Hard cgroup v2 physical memory limit (memory.max) 2048 MiB and 768 MiB, memory.swap.max=0; identical 8192 assets / 1000 events per workload, four isolated process trees per cap (native point and D2 point; corrected native mixed and D2 mixed). Whole process tree, including temp-file cache and digest replay. CPU, wall, process HWM, cgroup memory peak/current/stat/events, CPU stat, block I/O, DB bytes, exact counts and digests. Single worker per mode per limit (diagnostic, not repeated benchmark). Low cap native OOM only accepted if kernel OOM-kill counter proves it; candidate must complete with exact requested results and no OOM, high cap all must complete. Strict cap does not imply arbitrary growth or D2 adapting block size dynamically. No VM address-space ulimit substituted for physical memory.
- Falsification: upstream failure, mismatch of case outcomes, missing D2 execution, changed projection/counts/GETs, failed candidate or invalid cap evidence must be reported as failure/blocked. Distinguish environmental test setup from product. No paid runners, no M5, no PR/stage crossing.

## Checkpoint
Code f620c8df32c92203a633af4dca3fe513c5685c68, [CI 53113870213](https://github.com/Johnny-Kao/physrisk-research/actions/runs/53113870213), six jobs in progress. NOT YET VERIFIED.

## Hard-cap results (CI 53113870213, both cap jobs SUCCESS)
Point native uses unmodified upstream sampling/impact/event; mixed native uses corrected Union sampling. Each candidate has the same 163840 impacts, 122910 measures, point 252538 quantities/744 GETs, mixed 252568/828; exact digests equal previous verified point/mixed records. Full replay under the same cgroup. Normalized MiB = bytes / 2^20 or KiB / 1024. Process RSS includes shared pages charged outside cgroup, cgroup peak tracks charged memory incl file cache; metrics are not interchangeable.

| cap MiB | mode | status | cgroup peak MiB | core HWM MiB | core CPU s | core wall s | total cgroup CPU s |
|---:|---|---|---:|---:|---:|---:|---:|
|2048|point-native|PASS|884.672|1021.211|36.618|36.614|50.165|
|2048|point-output|PASS|572.797|484.430|42.022|44.356|60.085|
|2048|union-full|PASS|1015.570|1201.953|47.403|46.958|58.610|
|2048|output|PASS|697.945|610.477|49.389|50.582|66.862|
|768|point-native|kernel OOM exit 137|limit|N/A|N/A|N/A|50.610|
|768|point-output|PASS|615.441|484.262|70.436|74.896|101.184|
|768|union-full|kernel OOM exit 137|limit|N/A|N/A|N/A|41.271|
|768|output|PASS|706.746|617.699|88.009|92.255|118.841|

Low-cap native both oom_kill=3 (group process tree killed), D2 both oom_kill=0 and max=0. No swap allowed in each cgroup. D2 temp SQLite bytes 286371840 point / 286511104 mixed at both caps. Block I/O write bytes high point 854167552, mixed 853864448; low point 854171648, mixed 853856256 (includes journal/cache writes, observed cgroup device counters, not allocated file size). High job AMD EPYC 9V45 vs low Intel Xeon Platinum 8573C; different machines, single run per cap, no causal CPU penalty inferred from cap comparison. Both resource jobs pass. High and low peak/bytes prove this exact workload fits under low hard limit; dynamic budget scheduling or arbitrary scale NOT proven.

## Upstream suite first attempt — coverage harness failure
All four original native/reference and guarded runs passed tests (327 passed, 27 skipped each; guarded native event fallback=21); coverage guard failed because D2 imports preceded pytest-cov initialization (module-not-measured warning). 3.14 native 85.30% vs guarded 64.02%; no test assertion failure; explicit D2 smoke and JUnit comparison skipped on first run. Fix isolated to pytest plugin activation during pytest_sessionstart, after coverage startup, with threshold unchanged; [follow-up CI 53114279589](https://github.com/Johnny-Kao/physrisk-research/actions/runs/53114279589), branch research/d2-upstream-coverage-ci-20270101, code 1d6f86705807ddfeadf51d75d7bfde28d1ad46ca. Only upstream jobs repeated. No resource re-run. Follow-up remains pending.
