# Phase 5 — integrated execution (research checkpoint)

Hypothesis: an explicit request-scoped execution plan and guarded typed consumers can
compose with the existing native PhysRisk public model interfaces, correct mixed
sampling, and preserve impact distributions while releasing projected input
references at their last consumer. Competing explanation: the current provider
already consolidates common reads, and numerical changes or output retention may
dominate any apparent gain. Falsifier: mismatch in native-compatible results,
missing/failure classification, custom dispatch, or no measurable equal-output gain.

Scope: existing independent research repository, same upstream baseline
dda6a46f1ea17c6fd5f820b5e6560a14b8826393. Synthetic local Zarr inside Ubuntu
Actions, pinned locked dependencies, single BLAS thread. 128 asset correctness
and 1024 asset benchmark, 3 independent subprocess trials, 15-minute runner
budget. No staging, upstream or M5. No financial output or remote-store claim.

The plan does not yet perform streaming downloads, deduplicate response identity
or change legacy resource ownership. A full-detail result intentionally retains
hazard/event/vulnerability outputs; projected mode is a different internal
result contract, compared only against the native projected calculation.
No threshold for automatic spatial tiling is asserted.

Status: implementation/harness staged in research only; CI pending.
