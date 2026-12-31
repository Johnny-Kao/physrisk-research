# #664 C3 Research results

- C2 base: `08e4aea02776d3c4b4f9026771b252990ed4aca8`, upstream baseline `dda6a46f1ea17c6fd5f820b5e6560a14b8826393`. C3 initial `50bad02697bc17670c2cdda4a3fe76a8b1fee66d`, test-fixture fix `16dd3bcea83070a6b314957914490599ff5d70c3`. [CI 52890550012](https://github.com/Johnny-Kao/physrisk-research/actions/runs/52890550012) SUCCESS (job 163741218514). First [CI 52890208944](https://github.com/Johnny-Kao/physrisk-research/actions/runs/52890208944) passed offline regression, stopped on research fixture missing abstract applies_to. Fixed fixture only.
- Tested source SHA-256 (exact prepared files persisted):
  - hazard_data_provider.py: b59222efc2d947cf6515a3d9a67d997d0346d7687d6dd02779ad4922deb3b23c
  - pregenerated_hazard_model.py: 1556fcefd77f83023c1c08b689a57c4003dc48d647153c1bc06233caee291277
  - zarr_reader.py: f6b40af4d2548c24a027ae078e2bf22a1c31e5456fddeb2e9bed03f3b13e6f2f
  - vulnerability_model.py: eb1d4e11a696665cca3648bb8110560d05bb2f74e48b3ba5dcc819a400651b68
- Native lint/format and offline regression: 272 passed, 21 skipped, 6 deselected, 447 warnings (74.00 s).
- Mixed order, buffer None/0/positive, direct geometry, WRI, generic model request construction, rotated raster, both split global longitude conventions, scalar custom provider, cascade, temporal reduction, native public floor parity, nonfloor linear/max/min parity (4 physical/4 unique chunk GETs each), tiled existing chunk limiter (3 concurrent reads) and cancellation PASS. Legacy point sentinel normalized, legacy floor area sentinel preserved rather than implicitly changed. Geometry wins over model buffer as existing WRI; this remains a proposed scientific contract for maintainer confirmation, not evidence of maintainer agreement.
- Native calculate_impacts on 128 assets: 2560 rows (2184 valid, 376 NO_DATA), 3840 requests, 467 custom calls, max mean error zero vs research union reference; 701 physical/unique GETs both. Diagnostic single-run CPU 0.668 C3 vs 0.509 prototype, not controlled system-wide speed claim.
- Same job, three fresh processes per mode, alternating order, same digest within workload. Synthetic Zarr MemoryStore; A is interpretation of Joe's geometry-list proposal using legacy selector/reducer, not Joe's implementation. C2 and C3 source overlays restored each fresh run.

| Workload | Mode | CPU s | Wall s | Peak RSS KiB | Physical/unique GETs |
|---|---|---:|---:|---:|---:|
| 4096 mixed | A | 0.770486 | 0.765972 | 200844 | 192/192 |
| 4096 mixed | C2 | 0.444776 | 0.439522 | 200552 | 192/192 |
| 4096 mixed | C3 | 0.445298 | 0.439031 | 200672 | 192/192 |
| 513 incl large polygon | A | 9.173624 | 9.167242 | 607116 | 384/384 |
| 513 incl large polygon | C2 | 0.232563 | 0.218974 | 219968 | 384/384 |
| 513 incl large polygon | C3 | 0.192705 | 0.183682 | 220196 | 384/384 |

C3 vs C2: mixed CPU +0.12%, RSS +120 KiB, large CPU -17.1%, RSS +228 KiB. C3 vs A: mixed CPU -42.2%, large CPU 47.6x, RSS -63.7%. Raw samples and digest:

```json
[
  {
    "workload": "4096_mixed",
    "mode": "A",
    "n": 4096,
    "digest": "cdf96d4edb2d1f5459d7e0ccb15df428cd22a8c90e928b64179aabbed84c7adc",
    "wall_s": 0.7608154549999995,
    "cpu_s": 0.766727202,
    "peak_rss_kib": 200964,
    "chunk_gets": 192,
    "unique_chunks": 192
  },
  {
    "workload": "4096_mixed",
    "mode": "C2",
    "n": 4096,
    "digest": "cdf96d4edb2d1f5459d7e0ccb15df428cd22a8c90e928b64179aabbed84c7adc",
    "wall_s": 0.4395221760000254,
    "cpu_s": 0.4447756489999999,
    "peak_rss_kib": 200432,
    "chunk_gets": 192,
    "unique_chunks": 192
  },
  {
    "workload": "4096_mixed",
    "mode": "C3",
    "n": 4096,
    "digest": "cdf96d4edb2d1f5459d7e0ccb15df428cd22a8c90e928b64179aabbed84c7adc",
    "wall_s": 0.43903059599998073,
    "cpu_s": 0.445298038,
    "peak_rss_kib": 200916,
    "chunk_gets": 192,
    "unique_chunks": 192
  },
  {
    "workload": "4096_mixed",
    "mode": "C3",
    "n": 4096,
    "digest": "cdf96d4edb2d1f5459d7e0ccb15df428cd22a8c90e928b64179aabbed84c7adc",
    "wall_s": 0.43684712699999295,
    "cpu_s": 0.44165714899999986,
    "peak_rss_kib": 200560,
    "chunk_gets": 192,
    "unique_chunks": 192
  },
  {
    "workload": "4096_mixed",
    "mode": "C2",
    "n": 4096,
    "digest": "cdf96d4edb2d1f5459d7e0ccb15df428cd22a8c90e928b64179aabbed84c7adc",
    "wall_s": 0.4402317720000042,
    "cpu_s": 0.4456940839999999,
    "peak_rss_kib": 200644,
    "chunk_gets": 192,
    "unique_chunks": 192
  },
  {
    "workload": "4096_mixed",
    "mode": "A",
    "n": 4096,
    "digest": "cdf96d4edb2d1f5459d7e0ccb15df428cd22a8c90e928b64179aabbed84c7adc",
    "wall_s": 0.7734639199999833,
    "cpu_s": 0.77909311,
    "peak_rss_kib": 200720,
    "chunk_gets": 192,
    "unique_chunks": 192
  },
  {
    "workload": "4096_mixed",
    "mode": "A",
    "n": 4096,
    "digest": "cdf96d4edb2d1f5459d7e0ccb15df428cd22a8c90e928b64179aabbed84c7adc",
    "wall_s": 0.7659722699999918,
    "cpu_s": 0.770486027,
    "peak_rss_kib": 200844,
    "chunk_gets": 192,
    "unique_chunks": 192
  },
  {
    "workload": "4096_mixed",
    "mode": "C2",
    "n": 4096,
    "digest": "cdf96d4edb2d1f5459d7e0ccb15df428cd22a8c90e928b64179aabbed84c7adc",
    "wall_s": 0.4368800139999962,
    "cpu_s": 0.44162028899999983,
    "peak_rss_kib": 200552,
    "chunk_gets": 192,
    "unique_chunks": 192
  },
  {
    "workload": "4096_mixed",
    "mode": "C3",
    "n": 4096,
    "digest": "cdf96d4edb2d1f5459d7e0ccb15df428cd22a8c90e928b64179aabbed84c7adc",
    "wall_s": 0.4443985169999962,
    "cpu_s": 0.4511619789999999,
    "peak_rss_kib": 200672,
    "chunk_gets": 192,
    "unique_chunks": 192
  },
  {
    "workload": "large_shape",
    "mode": "A",
    "n": 513,
    "digest": "e77f9f1b9fa863b049351f107e1e9ccac62c0012ac63b294a3e6256694399320",
    "wall_s": 9.279234860000003,
    "cpu_s": 9.290002793,
    "peak_rss_kib": 607236,
    "chunk_gets": 384,
    "unique_chunks": 384
  },
  {
    "workload": "large_shape",
    "mode": "C2",
    "n": 513,
    "digest": "e77f9f1b9fa863b049351f107e1e9ccac62c0012ac63b294a3e6256694399320",
    "wall_s": 0.21749355000000037,
    "cpu_s": 0.230171872,
    "peak_rss_kib": 219900,
    "chunk_gets": 384,
    "unique_chunks": 384
  },
  {
    "workload": "large_shape",
    "mode": "C3",
    "n": 513,
    "digest": "e77f9f1b9fa863b049351f107e1e9ccac62c0012ac63b294a3e6256694399320",
    "wall_s": 0.18368232800000328,
    "cpu_s": 0.193068829,
    "peak_rss_kib": 220180,
    "chunk_gets": 384,
    "unique_chunks": 384
  },
  {
    "workload": "large_shape",
    "mode": "C3",
    "n": 513,
    "digest": "e77f9f1b9fa863b049351f107e1e9ccac62c0012ac63b294a3e6256694399320",
    "wall_s": 0.18452775899999097,
    "cpu_s": 0.19270528199999992,
    "peak_rss_kib": 220196,
    "chunk_gets": 384,
    "unique_chunks": 384
  },
  {
    "workload": "large_shape",
    "mode": "C2",
    "n": 513,
    "digest": "e77f9f1b9fa863b049351f107e1e9ccac62c0012ac63b294a3e6256694399320",
    "wall_s": 0.21991077300000939,
    "cpu_s": 0.23358007000000014,
    "peak_rss_kib": 220108,
    "chunk_gets": 384,
    "unique_chunks": 384
  },
  {
    "workload": "large_shape",
    "mode": "A",
    "n": 513,
    "digest": "e77f9f1b9fa863b049351f107e1e9ccac62c0012ac63b294a3e6256694399320",
    "wall_s": 9.063649868000027,
    "cpu_s": 9.06866981,
    "peak_rss_kib": 607116,
    "chunk_gets": 384,
    "unique_chunks": 384
  },
  {
    "workload": "large_shape",
    "mode": "A",
    "n": 513,
    "digest": "e77f9f1b9fa863b049351f107e1e9ccac62c0012ac63b294a3e6256694399320",
    "wall_s": 9.167241826000009,
    "cpu_s": 9.173624238,
    "peak_rss_kib": 607032,
    "chunk_gets": 384,
    "unique_chunks": 384
  },
  {
    "workload": "large_shape",
    "mode": "C2",
    "n": 513,
    "digest": "e77f9f1b9fa863b049351f107e1e9ccac62c0012ac63b294a3e6256694399320",
    "wall_s": 0.21897449200000096,
    "cpu_s": 0.2325630139999999,
    "peak_rss_kib": 219968,
    "chunk_gets": 384,
    "unique_chunks": 384
  },
  {
    "workload": "large_shape",
    "mode": "C3",
    "n": 513,
    "digest": "e77f9f1b9fa863b049351f107e1e9ccac62c0012ac63b294a3e6256694399320",
    "wall_s": 0.1821557060000032,
    "cpu_s": 0.1913827509999999,
    "peak_rss_kib": 220204,
    "chunk_gets": 384,
    "unique_chunks": 384
  }
]
```

Decision G06: GO for C3 research candidate review, not staging approval. The common floor execution path now serves both public shape read and mixed samples, and nonfloor mixed mode reuses existing selectors/reducers rather than a second read. Private legacy floor-selection helper remains available for compatibility/research comparator; avoid maintaining parallel production floor executors. Not proven: remote S3 latency, general nonfloor very-large shape memory, unsplit antimeridian, shape-aware resource ownership (existing centroid coverage retained), every custom provider/subclass, and universal scientific equivalence. Local window 16 MiB and scalar dependency threshold provisional. No formal claim of minimum possible code or complete scientific contract. No M5, Staging, or upstream mutation.
