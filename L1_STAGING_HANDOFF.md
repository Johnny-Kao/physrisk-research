# L1 — Research to Staging handoff

- Base: os-climate/physrisk main `d0d2422c7e7d9ecd0d9fbc1c224a01797bf9cb04`.
- Selected Research HEAD: `3b8d23c5318e4cbbb7431efc863a554b930bccd9`.
- Staging: Johnny-Kao/physrisk, `staging/l1-sparse-portfolio-cap`, HEAD `e50de6b0161da03dca325eb8f3e0dc624108814f`.
- Scope: sparse cap contributions in the existing Monte Carlo portfolio aggregation loop. Production delta is identical to the selected Research delta. New upstream-facing regression test covers stable metadata and three mutations. No research workflows or harnesses in the submission branch.
- Invariant: the first batch establishes all result keys and contribution records; later batches skip only absent loss pools with nonnegative cap while asset metadata is unchanged. Check all asset IDs and aggregation IDs after acute callback execution. A detected change permanently restores the original cap loop for that simulation. Preserve order, provider calls, severity generation, insurance, and gross/net records.
- Research validation: https://github.com/Johnny-Kao/physrisk-research/actions/runs/49703519480 (5/5 jobs; 39 contract cases including 6 matching baseline exceptions, 45 extension cases, 33 native regressions). Ten thousand assets: 8.35x; 100,000 assets / 50,000 events / 1% active assets: 58.77 s to 7.12 s (8.25x). Peak RSS 599252 to 606212 KiB (+1.16%). Workloads are synthetic and benchmark aggregation, not hazard data fetching or all project operations.
- Rejected: unconditional first-batch pruning (three real metadata mismatches); combining further optimizations (little incremental gain versus L1 and larger scope); L5 and B/C remain independent Research candidates. Original baseline exceptions are not fixed by this PR.
- T3: exact Staging SHA, full offline suite for Python 3.11/3.12/3.13, native pre-commit and package build, repeat contracts and eight workload benchmarks with independent-process RSS, isolated exact #651 patch overlay. #651 files do not overlap L1. Upstream-specific security/audit/SBOM/metadata checks and nonblocking 3.14 remain CI-only until verified separately. Do not claim T3 pass before checking actual artifacts.
- Public commit identity is existing git configuration; do not rewrite attribution without explicit authorization.
- Production publication not authorized.
