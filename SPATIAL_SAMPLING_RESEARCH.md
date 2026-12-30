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
