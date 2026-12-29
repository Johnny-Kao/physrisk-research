# PhysRisk #663 matrix T1 decision batch

Exact code under test: joemoorhouse/physrisk@beef39ffb55831161998b7562558375278fa32d9, checked out separately by CI. Research control branch is based on prior Research main to retain evidence/harness history; no inherited upstream workflows. All computation on GitHub Actions Ubuntu 24.04; no local test/build. No Staging/upstream mutations.

- V1: rectangular finite per-asset probability matmul vs batch matmul (isolated kernel).
- V2: actual deterministic identity VulnerabilityDistrib construction/copy/multiply vs direct finite vector, only where details not requested (isolated memory/CPU prototype).
- V3: native #663 aggregate_impacts with gross/net, mixed acute/chronic, 64 portfolios; no-drilldown experimental mode. Compare full portfolio arrays, stats, and scores; original native tests separately. Does not change API or claim every caller can skip details.
- V4: controlled pre-sampled common arithmetic/insurance/cap/group reduction; fixed RNG-generated inputs, no real provider/callback/RNG-contract change.
- V5: shared-grid native ExceedanceCurve interpolation batch, not #651 CDF/chronic heat overlap.
- V6: controlled independent seeded portfolio groups, preserve exact mean/quantiles/semi-deviation; compare all buffers retained vs streaming group finalize. Does not prove global random sequence equivalence for native simulation.

Fail hard on shape/numerical mismatches (rtol=1e-12, atol=1e-13). Three fresh processes per variant, same fixed input seed, paired/reversed order, wall and CPU time, Linux peak RSS; baseline process includes setup memory. V1/V4/V5 inputs prebuilt; V6 includes deterministic input generation, V3 includes native calculations (assets built before timer). Single thread BLAS. No end-to-end or production speedup claims for kernel probes. This is T1 only, not T2/T3. Next: inspect artifacts and choose only material candidates for native differential research; no upstream submission.
