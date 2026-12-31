# Ideal architecture D — semantic scopes before physical scheduling

Research only; C3 staging and PR #664 remain parked. Scope: ideal execution architecture independent of current PR size. Baseline e518908583dea7bf863e8d072ae8bb0fc5e92288; the existing Phase 5 prototype materializes every HazardDataResponse via _download_data_consolidated before consumers run.

## Causal hypothesis and decision

A request-scoped dependency plan can remove work and bound data lifetimes, but execution tiles cannot define scientific semantics. Existing provider performs resource ownership across an entire compatible batch; the temporal extrapolation check uses np.all across all covered coordinates of the resource, not individual rows. Slicing into independent native calls can change ownership or the monotonic repair decision. The latter is an explicit native oracle, not a claim that current repair is scientifically ideal.

Falsifier: same native request scope, different tile boundaries or processing order, different observed values/errors/provenance. Treat a split-call result mismatch as evidence against naive scheduling, not as approval to change scientific policy.

## Layering for ideal D

1. Request/output requirements + existing model selection. Preserve request identity, custom provider/model dispatch and callback order; only proven pure operators can be reordered.
2. Semantic plan: use existing HazardResourceSelector, ScenarioYearResolver, SamplingSpec concept, ownership rules, units/CRS/missing-data/error policy. Metadata validation may be a prerequisite. Plan semantic scopes independently of tile size.
3. Physical dependency lowering: source identity includes resource/path, revision/store, coordinates, sampling and effective operator parameters. Share physical chunk reads across distinct logical requests only when raw data identity is established. Do not pool mutable response objects. Source aliasing is not implied by scenario labels.
4. Execution: budget and liveness for metadata, decoded chunks, interpolated rows, model inputs, and outputs. Per-consumer dependency counts, not only byte cache. A semantic scope can span many bounded tiles; native point/shape operators used where applicable.
5. Scope barriers: temporal extrapolation currently needs batch-global monotonic predicates; uncertainty regarding later failures/units must be resolved before externally committing results or side-effectful custom calls. A scope may need provisional compact outputs, spill/replay, or conservative native fallback. No promise that all workloads are one-pass or bounded strictly by tile size.
6. Native outputs: keep detailed results when requested; otherwise use existing scalar/event-store/TailStore and portfolio accumulators. Correlated events and exact tail/approximation flags remain their existing contract.

## First proof (not an integrated scheduler)

research_ideal_contract_scopes.py calls the real CascadingHazardDataProvider.get_scenarios_and_years on deterministic synthetic source arrays. Compare original full-scope call vs independent one-row calls for a constructed extrapolation counterexample, then demonstrate a two-phase tile reduction: global predicates accumulated across tiles; provisional combined rows held in test-only disk-backed output; finalize exactly the native rule. Test both monotonic directions, mixed, NaN, interpolation, constant, single bin and permutation. This checks semantic feasibility, not actual remote store, production memory, I/O throughput or full pipeline. Disk-backed spill is a proof mechanism, not a production recommendation. No external custom side-effect ordering change.

## Decision gates

- If native split differs and deferred finalization matches: separate semantic scope from physical scheduling in D; never split at a scientific boundary merely for memory.
- If deferred rule mismatches: preserve full native scope until explained; no claim of bounded execution.
- Follow-up (only after result): build a source/consumer incidence plan around original global ownership, then demonstrate incremental native processing on actual Zarr with equivalent full input scope, explicit barriers/fallback, no duplicate physical GETs within validated scope, and fresh-process CPU/RSS. Do not simply rerun Phase 5.
- Measure peak working set separately from requested full outputs and plan metadata. Avoid claiming a strict total-memory bound with unbounded required outputs or arbitrary custom models.

No Staging, no upstream, no M5; one limited cloud gate. 

## Result — 2026-12-31 JST

[CI 52926935426](https://github.com/Johnny-Kao/physrisk-research/actions/runs/52926935426) SUCCESS, job 163860187046, exact workflow commit 49a5f257aa296b0e752b155f81e6a1d6a5ff83d9. Native full scope [[0,-1,2],[0,-1,6]] vs split [[0,0,2],[0,-1,6]]. Deferred scope finalization: all 42 comparisons exact (7 cases × 2 permutations × 3 tile sizes). Therefore naive splitting is falsified under the native temporal contract; adopt semantic/physical scope separation in D research design. Test fixture mocked the array read boundary; output memmap proof does not establish actual memory/CPU/chunk improvements. Actual Zarr consumer integration remains NOT TESTED for this experiment. No production changes. Next: actual source/consumer incidence and safe incremental execution respecting semantic barriers.
