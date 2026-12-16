# PhysRisk performance research

Independent research repository. Upstream: https://github.com/os-climate/physrisk ; baseline d0d2422c7e7d9ecd0d9fbc1c224a01797bf9cb04. Apache-2.0 license and original history retained.

Scope: B — Beta CDF matrix batching; C1 — avoid unused Gaussian copula calculations. No changes to scientific models or upstream submissions. Exclude PR #651 (head c03a20b49d98d6e93cb4835966e5206112146dd4); candidate benefits must be independent of its changes. A, E, F deferred because of active upstream work; C2 deferred until C1 evidence.

T0: establish locked Python 3.12 environment and native workload call profiles. T1: independently compare minimal candidates against the exact baseline and, if applicable, a compatible #651 baseline; test numerical equivalence, fallback and boundary behavior, RNG state and exception contracts, negative controls, runtime and peak RSS. Stop if runtime materiality is insufficient or a contract cannot be preserved. Timing under cProfile is diagnostic only, not a benchmark.

Inherited workflows and dependency automation removed from active tree to avoid unintended runs; original files remain in upstream history. GitHub Actions only for tests and benchmarks. No staging or upstream mutation.
