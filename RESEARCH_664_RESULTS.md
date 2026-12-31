# #664 integrated sampling — validation checkpoint

**Decision: Research PASS for tested fixture scope; GO for design review / REVISE before Staging.** No staging/upstream publication authorized.
Pinned upstream `dda6a46f1ea17c6fd5f820b5e6560a14b8826393`; direct candidate tested `1297d03f45199deacca47d4ffa2c997b1e5af75b`; [workflow run 52885521448](https://github.com/Johnny-Kao/physrisk-research/actions/runs/52885521448), job 163724551357, SUCCESS. Supersedes the initial pending status in candidate_664/RESEARCH.md. Three actual upstream source overlays, git diff --stat 381 additions / 22 deletions. No research monkeypatch in candidate path; comparator subclass only. No M5.

Existing data retrieval: 20 passed, 1 skipped, 12 warnings. Independent same-coordinate five-request oracle yields 1010, 1010, 1511, 1112, 1211 (first band); same when order reversed, 3 GETs/3 unique in each. Legacy no-data, custom scalar provider, legacy cascade, temporal max-before-interpolation and rotated CRS oracles PASS. Actual native calculate_impacts 128 assets, 3840 hazard requests, 2560 impact rows (2184 valid, 376 no data), 467 custom model dispatch calls, max mean error 0 vs prior Phase 4/5 union prototype, matching details and 701/701 physical chunks each. Single-run full pipeline diagnostic 0.862 vs 0.993 CPU s (reference prototype, candidate), not a controlled end-to-end speed comparison.

Matched one-resource full HazardModel retrieval; synthetic Zarr MemoryStore, Ubuntu 24.04 Python 3.12 locked environment, three new-process trials per mode, matched output fingerprint across all six trials. A = prior research interpretation of Joe's shape-list direction (not his final code), shares the same Cartesian ownership. Peak RSS includes fixture/import overhead. Large polygon contains ~2.86M scalar cell dependencies. Results:

| Workload | Mode | CPU s | Wall s | Peak RSS KiB | GETs/unique |
|---|---|---:|---:|---:|---:|
| 4096 mixed | A | 1.342165 | 1.335421 | 199156 | 192/192 |
| 4096 mixed | candidate | 0.809497 | 0.802510 | 199456 | 192/192 |
| 513 incl. large shape | A | 14.865078 | 14.874320 | 607296 | 384/384 |
| 513 incl. large shape | candidate | 0.361131 | 0.344788 | 217972 | 384/384 |

CPU -39.7% ordinary, 41.2x large; large peak RSS -64.1%. No GET reduction relative to A because both share physical reads. Do not claim real production performance, remote-store speed, or general full pipeline speedup. Large benefit includes avoiding Shapely MultiPoint construction, not exclusively tiling or architectural planning. Nonfloor area keeps old reducer in separate read; ambiguous global antimeridian guard and region clipping semantics require agreement; no tuning of 1M estimate threshold or validation of all geographic/geometry policies; no guarantee across resource aliases or different hazard/hint batches. Fallback and extrapolation policy unchanged. Direct candidate needs further simplification and scoped regressions (full existing offline suite, broader CRS/geometry and nonfloor semantics) before Staging. Do not expand into compiled vulnerability or financial layers. No Staging or upstream mutations.
