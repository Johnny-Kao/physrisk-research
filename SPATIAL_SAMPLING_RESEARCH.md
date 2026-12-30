# Spatial sampling research — 2026-12-31

Pinned upstream: dda6a46f1ea17c6fd5f820b5e6560a14b8826393.

Hypothesis: keep each request's spatial sampling operation independent from the
physical read. A uses native geometry-list max reader; B retains point versus
area and merges raw pixel dependencies per resolved source. Both use real Zarr
MemoryStore, not a fake reader. Native hazard model serves as negative control.

Scope: regional EPSG:4326 synthetic grid, legacy floor polygon sampling and
native point modes, no end-to-end integration of B with provider or model.
Geometry coverage at boundaries is a candidate policy only. The experiment does
not decide asset-only versus model-defined buffer, year interpolation order,
fallback ownership, projected/antimeridian geometry, or area interpolation.
A_exact reports a fair comparator with exact same source incidence as B; absence
of chunk GET savings against A_exact is an expected and valid result. A is an
interpretation of the maintainer's direction, not a submitted implementation.

Run via Research branch Actions; no staging or upstream modifications.

## Checkpoint — verified 2026-12-31 JST

Tested commit: 259763d22f50f7790b00367430ebcd912021c97e
GitHub Actions: https://github.com/Johnny-Kao/physrisk-research/actions/runs/52843718826 (success).
Initial run 52843516837 failed the sparse oracle because the performance fixture
included the intentionally missing sentinel at row 20, column 20; changed the
sparse area footprint to exclude that cell, preserving the separate no-data test.

| Case | Native / A (existing reader shape list) | B |
|---|---|---|
| Same coordinate, point/0m/500m buffer/horizontal/vertical polygon | Native all 1010; all 1511 when buffer request first; A exact [1010,1010,1511,1112,1211] | Exact, order invariant |
| Missing legacy value | A returns -9999 | NaN |
| Linear points with floor area on same array | A linear Point raises AttributeError | Analytical point 1010 and 1010.25; area 1112 |
| Floor polygon hole and multipolygon | Exact | Exact |
| External regional geometry | A wraps to opposite raster edge (1102) | NaN under provisional clipping policy |
| Sparse source demand, 128 requests | A Cartesian 128 chunk GETs; A exact 64 | 64 GETs; 640 scalar dependencies to 512 unique |

No end-to-end B provider implementation exists. The direct reader test confirms
that semantic operations can be preserved while sharing physical reads, and
shows existing reader defects that also could be fixed in an improved A.
No runtime or memory superiority has been established. Current B floor-area
coverage policy is provisional and restricted to the test grid; arbitrary CRS,
global wrapping, linear area interpolation, cascade/provenance and year
interpolation order remain untested. Next decision gate: integrate B after
resource ownership is resolved; implement corrected A comparator with exact
source demands, compare numerical contracts and CPU/RSS in representative cases.
No Staging or Upstream changes.

## Phase 2 — native provider integration, verified 2026-12-31 JST

Tested commit: 5e47a4a2eb4eee8f81e9737fffe23a7cf8f3038c
GitHub Actions: https://github.com/Johnny-Kao/physrisk-research/actions/runs/52847769252 (success).
Both phase-1 oracle and phase-2 provider experiment passed. Upstream baseline
unchanged: dda6a46f1ea17c6fd5f820b5e6560a14b8826393.

ResearchModel transports point/buffer/WKB geometry through a minimally modified
copy of the pinned native batch method. ResearchProvider subclasses the actual
native cascading provider; task-local scope preserves its coverage ownership,
source/year resolution, weighted aggregation, units checks, error propagation
and result assembly. A uses the existing geometry-list reader; B unions raw
per-source pixel dependencies. Cartesian source-demand selection is deliberately
unchanged in this phase. ContextVars are experimental glue, not a proposed API.

### Scientific observations

- Actual WRI thermal flood model requests buffer=1000m for a point-like asset,
  buffer=0 for explicitly configured model radius, and geometry instead of
  buffer for explicit footprint, 250m Asset convenience buffer or explicit WKT
  Point. Synthetic 0.5km-offset hotspot: default model gives [9,12] at return
  periods 10/100; all four other forms give [1,1]. Both A and B match the
  independent oracle over scenario and historical requests; B also reversed.
  This demonstrates meaningful non-equivalence, not that any one footprint is
  universally scientifically appropriate.
- Same shape, moving hotspot, two source years 2030/2050. Current native
  max-then-interpolate yields [10,20] at 2040 and 2060; interpolation-then-max
  independently gives [5,10] at 2040 and [15,30] at 2060. A and B preserve
  native spatial-before-temporal semantics, including point [5,10] at 2040.
- Native cascade, A, B exactly match all point results, response units/indices,
  failure reasons and resource path templates for regional versus wide
  coverage. Crucially, overlap location's ssp585 request returns [200,200]
  when executed alone but fails "out of bounds" when ssp245 is also requested:
  preferred resource supplies only ssp245 yet claims that coordinate for
  the whole Cartesian batch. Pair-local candidate returns [200,200] for the
  otherwise identical ssp585 request, and preserves the ssp245 regional
  response. This is an existing, documented ownership rule with batch-dependent
  observable results; not a new B regression or an approved policy change.
- Geometry crossing source boundaries: native-style centroid ownership with B's
  candidate clipping gives [100,100] from wide when centroid outside regional,
  [10,10] from regional when centroid inside. No cross-source mosaic/fill is
  attempted; full-geometry coverage is a scientific policy question.
- All missing data in a claimed resource yields native acute response [0] at
  return period 100, rather than fallback (native point and B area). Missing
  source, inconsistent interpolation units, and inconsistent point coverage
  propagate the same exceptions in native and B.

### Decision / next gate

REVISE / continue research: the proof-of-concept now runs the actual
HazardModel -> CascadingHazardDataProvider -> native Zarr path for synthetic
regional floor sampling, but is not a production integration. Neither A nor B
alone resolves the existing cross-scenario resource-ownership contract. Next:
define explicit legacy vs request-local ownership, implement a sparse plan that
shares reads across independently claimed requests, then compare results with
single-request oracle, exact source provenance and actual GET/CPU/RSS.
Do not change default fallback, spatial/temporal order or model buffer defaults
without explicit scientific/maintainer decision. Arbitrary CRS, global wrapping,
non-floor area interpolation and representative real data remain untested.
No Staging or Upstream changes.

## Phase 3 — sparse request-local ownership and shared reads, verified 2026-12-31 JST

Tested commit: ca1a80f46922a0c7c1ca376d9036242e890f7c84
GitHub Actions: https://github.com/Johnny-Kao/physrisk-research/actions/runs/52850459368 (success).
Phase 1, Phase 2, Phase 3 correctness and benchmark all passed. Pinned upstream
dda6a46f1ea17c6fd5f820b5e6560a14b8826393 unchanged.

Research-only SparseModel/SparseProvider retain native model grouping, use the
native scenario/year resolver and centroid bounds checks, and compile actual
(sample, requested-pair) incidence into explicit claims with resource path,
concrete input paths and weights. Each concrete path is read once per
compatible batch, with only its claimed sampling specs. A_sparse and B_sparse
use the exact same claim/dependency compiler; A uses native geometry-list
sampling, B uses distinct logical spatial reducers and a union of raw cells.
No production defaults changed. Weighted temporal reduction and response
conversion are research copies of native behavior scoped to each logical
request, not a wholesale production implementation.

### Correctness and newly discovered batch dependence

- Eleven mixed requests, eight independently claimed, three unclaimed.
  A_sparse and B_sparse exactly match research singleton results (including
  units, return periods, path templates, failure reasons); tested reversed
  ordering and selected sub-batch. B_sparse also matches native point-only
  singleton controls. Phase-2 legacy ownership differs for six of eleven:
  three recover a valid source and three change failure reason from out of
  bounds to no data available (singleton convention). Concrete path and
  weights recorded in CI claim trace. Missing data in claimed resource remains
  native acute zero, not fallback. Missing source, incompatible interpolation
  units and inconsistent point coverage raise the same error type/message.
- Five exact/interpolated/extrapolated requests share two concrete input
  arrays; B_sparse reads each once and matches the singleton oracle.
- New counterexample, native extrapolation monotonicity guard: 2030 and 2050
  curves at location A [1,11], [4,5], both increasing; location B [5,2],
  [7,1], both decreasing. For 2060, native singleton A gives [5.5,5.5]
  (monotonic correction), whereas native A in the same batch as B gives
  [5.5,2]. B_sparse restores [5.5,5.5] without changing B [8,0.5].
  This is independent of geometry, buffer and fallback. Native guard uses
  np.all across all rows; the per-request candidate scopes it to each row.
  This behavior change requires separate scientific/maintainer agreement.

### Matched benchmark (real Zarr MemoryStore, no cloud/S3 network)

Fresh process per trial, 3 trials per workload/mode, interleaved deterministic
order; initialization excluded from CPU/wall timing, but peak RSS includes
process/import initialization. Scientific response fingerprints identical
(values rounded to 5 decimals, indices, units and path template included).
A_sparse is a same-source-demand comparator on supported in-bounds floor data,
not yet a generally corrected A. pair_local is Phase-2 B grouped by
scenario/year, valid on these fixtures. Full individual measurements in CI.

| Workload | Mode | Concrete reads | Chunk GETs | CPU ms median | Wall ms median | Peak RSS MiB median |
|---|---|---:|---:|---:|---:|---:|
| 512 sparse mixed point/polygon | pair_local | 12 | 384 | 188.9 | 182.2 | 157.1 |
| 512 sparse mixed point/polygon | A_sparse | 4 | 128 | 261.4 | 223.9 | 157.1 |
| 512 sparse mixed point/polygon | B_sparse | 4 | 128 | 66.5 | 64.7 | 157.1 |
| 384 dense points | pair_local | 8 | 512 | 136.2 | 130.3 | 156.8 |
| 384 dense points | A_sparse | 4 | 256 | 213.6 | 183.1 | 156.8 |
| 384 dense points | B_sparse | 4 | 256 | 68.9 | 66.3 | 157.2 |

B_sparse reduces GETs 66.7% / 50% versus pair_local, but **none** versus
A_sparse with identical dependency plans. CPU 2.84x / 1.98x versus pair_local,
3.93x / 3.10x versus A_sparse. Timings are small workload, one runner,
in-memory; not validated on representative large arrays or network latency.
RSS has no meaningful improvement within these small-run observations.
The geometry-list implementation is a comparator, not the maintainer's
finished code. Do not ascribe the difference entirely to an architecture;
common source planning is independently responsible for GET savings.

### Decision / next gate

REVISE / research GO: request-local ownership and row-local temporal reduction
are a viable candidate but change deliberate legacy ownership and observable
failure classification. Cross-resource inconsistent unit policy under
request-local ownership, geometry coverage/mosaic, broader non-floor area
interpolation, global/CRS behavior, bounded source/plan memory and chronic
response contracts are not proven. The B area helper is still limited to
regional 2x64x64 fixtures. Next gate: generalize physical selection safely,
add mixed-source/units, CRS, bounds and request-level scientific policy
regression tests; then run representative scale and memory budget experiments.
No Staging, Upstream, or visibility changes.


## Phase 4 — general spatial execution and architecture alignment (2026-12-31 JST)

**Status: Research PASS for enumerated fixtures; full pipeline integration NOT TESTED.**
Tested commit: `cca392354694614f3a5c72fbe623efd965579820`.
[Final isolated Linux CI](https://github.com/Johnny-Kao/physrisk-research/actions/runs/52854327659):
correctness and benchmark completed successfully. The earlier benchmark run
[52854046742](https://github.com/Johnny-Kao/physrisk-research/actions/runs/52854046742) also passed;
its entrypoint omitted the new scaled provider case, corrected and executed in the
final run. Initial runs 52853520854 and 52853740529 failed on rotated-affine
handling and native list longitude modulo respectively; both were investigated
and corrected in the research harness/executor, not patched upstream.

- Regional EPSG:4326, EPSG:3857, rotated EPSG:3035, UTM EPSG:32632;
  varied raster dimensions, band counts, chunk shapes, boundary behavior.
  Explicit split periodic polygons (both longitude conventions), normalized
  missing values, floor area and point floor/linear/min/max interior verified
  against independent oracles. Ambiguous unsplit seam-crossing shapes,
  non-floor polygon interpolation and regional nonfloor edge assumptions remain
  explicitly guarded, not generally solved. Native rotated polygon indexing and
  global Python-list modulo counterexamples recorded; no claim of complete CRS support.
- Actual cascading provider fixture, 4,096 interspersed point/polygon requests
  across three concrete sources, region and wide extents, two scenarios:

| Ownership policy | Execution | Events | Chunk GETs / unique | Wall s |
|---|---|---:|---:|---:|
| Legacy | union | 2,720 | 128/128 | 0.961 |
| Legacy | tiled | 2,720 | 128/128 | 0.981 |
| Request-local | union | 3,424 | 160/160 | 0.659 |
| Request-local | tiled | 3,424 | 160/160 | 0.684 |

Both executors agree within each policy. The extra 704 events reflect an
intentional policy difference, not an optimization or proof of superior
scientific correctness. Source ownership / units / coverage require agreement
before altering the upstream default. Historical/future exact source aliases
validated; legacy inconsistent-unit rejection distinguished from per-request units.

### Final-run benchmark (three fresh subprocess trials per mode, median)

| Workload | Mode | GETs | Selection calls | Max raw read B | Wall ms | CPU ms | Peak RSS MiB |
|---|---|---:|---:|---:|---:|---:|---:|
| 4,096 mixed | union | 192 | 1 | 177,952 | 539.0 | 544.5 | 177.90 |
| 4,096 mixed | tiled | 192 | 96 | 65,536 | 566.3 | 573.3 | 177.89 |
| 513 large shapes, ~2.86M cells | union | 384 | 1 | 11,435,424 | 754.8 | 763.7 | 582.68 |
| 513 large shapes, ~2.86M cells | tiled | 384 | 192 | 65,536 | 251.1 | 263.6 | 197.12 |

Identical result fingerprints and one GET per physical chunk in each comparison.
Large case Peak RSS -66.2% and wall time -66.7% in this run; previous run
572/236 ms, 582.5/197.2 MiB. Ordinary mixed case one selection is slightly
faster. Synthetic in-memory Zarr store, not remote S3 throughput. Max raw
read is not total memory; plan incidence may still grow with shape size,
and no global bounded multi-source scheduler has been validated. Tiled
execution is serial per tile in the research experiment.

### Architecture decision

See [ARCHITECTURE_ALIGNMENT.md](ARCHITECTURE_ALIGNMENT.md) for upstream evidence,
code seams, two-layer architecture and phased compatibility criteria. Keep
legacy cascade, current temporal order and public plug-in interfaces by
default. Use one selection for ordinary loads and evaluate bounded chunk/tile
execution above a measured work/memory threshold; no automatic threshold
validated yet. Separate source-policy research from physical optimization.
The next gate is real `calculate_impacts` integration with stable typed
vulnerability consumers and existing portfolio behavior, followed by real
network/storage and end-to-end memory validation.
Research only; no Staging, Upstream or visibility changes.
