# #664 – C2 Spatial Dependency Execution

Selected direction C. Research only; no staging or upstream changes.

- Upstream baseline: `dda6a46f1ea17c6fd5f820b5e6560a14b8826393`.
- Candidate: `a02dfb10845c3dbb6901ca1d28b647aa3ef351aa`; successful workflow preparation at `bf75e055040d1fe494dd1aee533e2ad201017022`.
- [Successful CI 52887528042](https://github.com/Johnny-Kao/physrisk-research/actions/runs/52887528042), job 163731274625. Earlier CI 52887397261 failed due to newer Ruff defaults flagging upstream code; pinned Ruff 0.14.13 to match upstream pre-commit.
- Exact three candidate files below were formatted by the successful CI and are persisted byte-for-byte; SHA-256 from the job:
  - `hazard_data_provider.py`: `07c84d000e43cc9d7aa92395d25b9c7ab87bb3fae3e91fad8755ff51b00564f8`
  - `pregenerated_hazard_model.py`: `1556fcefd77f83023c1c08b689a57c4003dc48d647153c1bc06233caee291277`
  - `zarr_reader.py`: `db77113ce764bbbe1ad5192f12cc1fa46f36ea1528ab54fbf1501426c4c055c6`
- Offline upstream suite: 272 passed, 21 skipped, 6 deselected, 450 warnings (67.45 s). Actual WRI buffer/explicit geometry, split antimeridian in both longitude conventions, and non-floor linear/max/min legacy parity passed.
- Full calculate_impacts: 2,560 impact rows (2,184 valid and 376 NO_DATA), 3,840 hazard requests, 467 custom calls, max mean error 0; both 701 physical/unique chunk GETs. Single diagnostic CPU measurement C2 0.562 s vs prototype 0.465 s; not evidence of a pipeline-level speedup.

## Controlled sampling benchmark

Three fresh process trials per mode, same output digest within each scenario. A is a research implementation of the maintainer's geometry-list proposal, not Joe's own code. C is the integrated candidate. Synthetic Zarr MemoryStore, not remote object storage.

| Workload | A CPU s | C CPU s | A wall s | C wall s | A peak RSS KiB | C peak RSS KiB | Physical / unique chunk GETs (both) |
|---|---:|---:|---:|---:|---:|---:|---|
| 4096 mixed | 0.707661 | 0.410710 | 0.703535 | 0.406968 | 181732 | 181920 | 192/192 |
| 513 with large polygon | 8.476048 | 0.226207 | 8.467570 | 0.218967 | 589016 | 200848 | 384/384 |

C2 removes duplicate request-to-sample spec creation, computes area bounding estimates once during plan building, and vectorizes selection validation. Non-floor paths retain separate legacy reads; threshold remains provisional; coverage/fallback semantics unchanged. No remote S3 performance or universal speedup claim. Future global scheduler, portfolio and vulnerability vectorization are outside #664.
