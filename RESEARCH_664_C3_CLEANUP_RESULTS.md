# #664 C3 final cleanup — validation checkpoint

Date: 2026-12-31 (JST). Research only; not Staging or Upstream.

- Upstream baseline: os-climate/physrisk@dda6a46f1ea17c6fd5f820b5e6560a14b8826393.
- Before cleanup: `9829673fc23c3913b37bfa3c6aff2ecc226bb58b`.
- Tested candidate: `2d1313cbc0ba7a9da9489f66638623da316f952a`.
- GitHub Actions: [52896914492](https://github.com/Johnny-Kao/physrisk-research/actions/runs/52896914492), candidate job 163762161835, SUCCESS.
- This evidence commit freezes the exact formatted source used by that successful job; it is not a separate CI run.

## Native source scope

Only `zarr_reader.py` changes against C3-before (37 additions, 50 deletions before formatter). Public floor selection uses the C3 dependency plan exclusively; private non-floor selectors/reducers retain linear/max/min logic. Empty public shape lists retain IndexError after array and metadata validation (clearer message). Existing legacy implementation is isolated in a research-only oracle, not a production fallback. No other production modules changed from C3-before.

Exact CI-formatted SHA-256:
- hazard_data_provider.py: b59222efc2d947cf6515a3d9a67d997d0346d7687d6dd02779ad4922deb3b23c
- pregenerated_hazard_model.py: 1556fcefd77f83023c1c08b689a57c4003dc48d647153c1bc06233caee291277
- zarr_reader.py: 46c91b75998d6c1c8fdc0cdef57a71ec53bc5419c24230ae584d30f10bdc3ff4
- vulnerability_model.py: eb1d4e11a696665cca3648bb8110560d05bb2f74e48b3ba5dcc819a400651b68

## Correctness

Native offline suite: 272 passed, 21 skipped, 6 deselected, 450 warnings (71.80 s). Native lint and format preparation succeeded. Independent legacy oracle parity for linear/max/min and public floor passed. Generic geometry/buffer, empty shape exception, existing tile concurrency limiter (3), tile cancellation passed. Full native calculate_impacts on 128 assets: 2,184 valid + 376 NO_DATA outputs; maximum mean error 0.0 against the union reference; both 3,840 logical requests, 2,688 distinct semantic requests, 1 hazard call, 467 custom calls, 1,920 keys, 701 chunk GETs / 701 unique chunks. Reference wall/CPU/RSS: 0.46245 s / 0.48914 s / 284,192 KiB; candidate 0.54731 s / 0.65980 s / 291,232 KiB. This is a correctness comparison, not a demonstrated whole-pipeline speedup.

## Paired reader benchmark

Same hosted runner; median of three fresh processes per configuration. A = legacy shape-list comparator, not Joe's actual code. C3-before = previous production candidate; C3-final = cleaned candidate. Synthetic data; peak RSS is process-wide, not isolated allocation.

| Workload | Mode | CPU s | Wall s | Peak RSS KiB | Chunk GETs | Unique |
|---|---|---:|---:|---:|---:|---:|
| 4,096 mixed | A | 0.760644 | 0.754900 | 182156 | 192 | 192 |
| 4,096 mixed | C3-before | 0.441577 | 0.436394 | 182196 | 192 | 192 |
| 4,096 mixed | C3-final | 0.447190 | 0.438786 | 182260 | 192 | 192 |
| 513 large-shape workload | A | 9.184514 | 9.176299 | 589596 | 384 | 384 |
| 513 large-shape workload | C3-before | 0.190584 | 0.181387 | 201768 | 384 | 384 |
| 513 large-shape workload | C3-final | 0.191684 | 0.182334 | 201800 | 384 | 384 |

C3_BENCH_PASS. C3-final vs C3-before CPU median changes +1.27% and +0.58%; RSS and chunk GETs essentially unchanged. No material cleanup effect established. C3-final versus A CPU -41.2% and -97.9%; second workload RSS -65.8%. No reduction in GET count against this comparator, which already deduplicates chunks.

## Scientific and scope decisions

Preserve C3 geometry-first, buffer-as-footprint-proxy reasoning consistent with WRI 10.46830/wriwp.21.00060 appendix A and the existing C3 hazard request semantics. The cleanup makes no new science-policy change. Auto-generated DefaultAssetFactory geometry provenance and pre-existing cell sampling semantics are unchanged. Legacy selector is retained only for research comparisons. This does not prove remote object-store performance or universal equivalence for every external/custom model; full offline suite includes skips/deselections. No upstream comment, PR, or staging branch modification was authorized.

Gate: Research cleanup complete; candidate ready for review and a future separately authorized Staging handoff.
