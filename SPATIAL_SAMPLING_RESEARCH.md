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
