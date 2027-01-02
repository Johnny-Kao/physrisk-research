# E3 — independent event sampling, 2027-01-02

Research only. Pinned unmodified upstream `os-climate/physrisk@ae20391976acc80ff358078a0bc5525e9b42ab8e`; research branch starts from its own main `d04515b4231abc638d1e98cfcc323767b7d6a85e` and checks out upstream separately. D2, E4/E5, C3, upstream and Staging remain unchanged.

## Hypothesis and scope
Native `ExceedanceCurve.get_samples` computes `np.where(uniforms > threshold,np.interp(...),0.0)`. A native finite float32 quantile row can use the same interpolation result directly if the left clamp and every repeated first CDF knot return positive zero. Otherwise zero the same excluded positions in the owned interpolation result in-place rather than allocate a second float64 result. This is a **data-motion/allocation** improvement, not a claim that np.interp stops visiting zero draws or changes the stochastic model. No persistent coefficient cache, no duplicate masked-only L3 experiment, no fused financial/reduction kernel. Direct-curve API unchanged. Exact source overlay in research runner changes only two curve-sampling call sites in `_run_simulation` (damage/disruption). No RNG shape/order, event classifications, financial, insurance, or aggregation changes. General invalid curves and non-native inputs retain native route; the helper's finite float32 input contract is supplied by native RNG. No claim for external correlation models.

Minimum expected array allocation benefit: eligible direct path eliminates one Boolean mask and one float64 result array; other path eliminates second float64 array with same threshold semantics. Native NumPy may already dominate interpolation time; eligibility guard may cost more than savings, particularly 1000-event rows. Falsifier: exact raw float bytes fail, native suite coverage/route/exact outcomes fail, or no material/repeatable local gain in realistic rows. Record direct/in-place route counts and zero loss density in actual native suite (not a representative production distribution). Park if realistic CPU gain is negligible and worker RSS unchanged; wide row result is diagnostic only. Do not expand scope or introduce JIT without a new rationale.

## Controlled experiment
GitHub hosted Ubuntu 24.04, Python 3.12, locked upstream dependencies, one BLAS thread. Contract: float32/float64 curve knots, duplicate threshold, signed zero, exact adjacent representable quantiles, strided/empty/singleton rows, mutable curve, direct API NaN, exact bytes. Native suite vs E3-only overlay: same tests and coverage gate, JUnit outcome parity and per-call exact native raw loss samples, route counts, no E4/E5 mutations. Synthetic sampling-only sparse/dense using native to_exceedance_curve and native float32 RNG: 4096 rows x 1001 events x 3 batches, alternating zero and positive leading ordinate. Wide 4 rows x 2 million events x 2 batches is diagnostic allocation control, not a representative batch. Fresh processes three repeats per mode, balanced order, same digest and final RNG state, CPU sampling/workload, wall, peak process RSS, /usr/bin/time metrics. No remote I/O, no whole-system resource improvement claim. One workflow, two jobs, 25 min timeout each, no local compute. Prior native matrix results are not rerun. Stop at decision, preserve failed runs.

Status: code candidate and harness written; validation pending. No integration with D2.

## Execution checkpoint

Research harness code `ece430823c9a7c630a5a384c7d1789dc880c4411`, workflow HEAD `f9dfd57a82a66cdf2b006925ad114eb244b2fde2`, [CI 53229043504](https://github.com/Johnny-Kao/physrisk-research/actions/runs/53229043504) IN PROGRESS (contract and benchmark jobs). Exact output and resource outcomes pending; no promotion until evidence read.


## Benchmark result — 53229043504 benchmark SUCCESS; candidate PARK for adoption

AMD EPYC 9V74, numpy 2.5.3, 108 standalone raw-bit cases passed. All 18 fresh processes have exact native/candidate digest and final RNG state within workload; candidate routes each realistic trial 6144 direct + 6144 in-place and diagnostic 4 + 4. Median of three trials per mode (seconds and KiB):

| Workload | Native / candidate sampling CPU | Native / candidate worker CPU | Native / candidate peak RSS |
|---|---:|---:|---:|
| sparse 4096 x 1001 x 3 | 0.118571 / 0.161902 (+36.54%) | 0.230511 / 0.274363 (+19.02%) | 59848 / 59784 (-0.11%) |
| dense 4096 x 1001 x 3 | 0.236791 / 0.279602 (+18.08%) | 0.348940 / 0.392366 (+12.45%) | 59788 / 59780 (-0.01%) |
| wide diagnostic 4 x 2M x 2 | 0.092221 / 0.075232 (-18.42%) | 0.217210 / 0.224849 (+3.52%) | 121900 / 137416 (+12.73%) |

Wall medians sparse 0.230525 / 0.274360; dense 0.348967 / 0.392371; wide 0.217220 / 0.224886. No meaningful normal-batch RSS reduction; normal CPU regresses beyond within-mode spread. Diagnostic wide sampling speed does not translate into worker speed/memory, fresh process RSS includes allocation, RNG and digest copies. Do not infer exact allocator attribution. Hypothesis of useful direct/in-place sampling allocation improvement falsified for tested workloads. Preserve result; do not merge into D2 or stage. Full native contract job still running. Further E3 work only on distinct mathematical hypothesis (e.g. true early-zero inverse interpolation, not another mask allocation rearrangement), justified by actual native route density and materiality. No new performance run authorized by this checkpoint.


## Contract CI first attempt: FAIL — harness isolation, not candidate equivalence

53229043504 contract job: native baseline 327 passed / 27 skipped, 85.75% coverage; 108 standalone exact cases PASS. Native test fixture `tests/test_data/inputs/test_api_hazard_model#hazard_cache.json` was rewritten by baseline tests even with default update flags; tracked-file guard correctly rejected the additional path after E3 overlay. Candidate suite was NOT RUN. Preserve red result. Contract-only workflow commit `700bd25e883fd255fd5adfde42535d66325c02eb` restores only the explicitly identified baseline-mutated fixture to pinned upstream before applying the same E3 source overlay, verifies clean tree, retains same tests, exact raw and JUnit assertions. No benchmark rerun and no candidate changes.

Contract-only [retry CI 53229300969](https://github.com/Johnny-Kao/physrisk-research/actions/runs/53229300969) IN PROGRESS; workflow-only change, exact same candidate. No other experiment in progress.
