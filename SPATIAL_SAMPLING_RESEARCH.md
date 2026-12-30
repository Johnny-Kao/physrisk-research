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
