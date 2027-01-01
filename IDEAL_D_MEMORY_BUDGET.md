# Research D — memory budget (50% end-to-end peak RSS target)

Research only, parent 4b9df7e3016bd8164fd8af93249fa9336b671395; pinned upstream e518908583dea7bf863e8d072ae8bb0fc5e92288. No staging, upstream, or local performance runs. Target is same requested distributions, measures and quantities; output details beyond distribution projection not requested. A pure native mixed sampling baseline is scientifically invalid (#664); corrected Union sampling with native impact/event computation is the reference, not unmodified upstream. D native-event and prior D spill are additional anchors.

## Candidate
Preserve native score loop and exact arithmetic, use research-only temporary SQLite mappings for score records and scope-specific financial quantity records; existing bounded event tile512 and exact ImpactStore unchanged. Assets and shared measure definitions preserve identity by reference. Keys remain in native insertion order; scope list is deduced from native measure key order. The known CompanyRiskMeasureCalculator reads only keys to discover scopes; invoking it scope by scope is equivalent for the fixture but not asserted for stateful custom models/providers. Temporary files support replay; no public dict replacement, no untrusted deserialization. Output serialization and file/cache costs count in core CPU/wall/RSS. Full output digest replay is outside the timed core; production API response materialization, remote storage and OS page cache costs are unvalidated. Scope-local result and financial state and global plan metadata can still grow.

## Checkpoint
Code HEAD 412ed2694072ed005bb3dd657be7823fa58c9d3b; [CI 53110715370](https://github.com/Johnny-Kao/physrisk-research/actions/runs/53110715370). Parity SUCCESS: 64 assets/1001 events, digest bdcb076c61135c9275025955793611f569469bad0367d1b16b928df9fbd82479 identical across D native-event, prior D spill and candidate; independent duplicate displayed asset ID, stable overwrite order, dtype/byte tests passed. Input VmRSS ~345 MiB (fixture import process floor). Two benchmark jobs 2048/1000 and 8192/1000, two repetitions per mode, in progress. 50% NOT YET VERIFIED. Existing C3 and prior D branches unchanged.

## Verified results — point reference
[CI 53111182431](https://github.com/Johnny-Kao/physrisk-research/actions/runs/53111182431) 2/2 SUCCESS, code 42fc8829f0074229def1cfaa95d9d5293cded40f. Independent pinned native Reader/Provider + native impact/event path for point-only fixture; requested distribution, measures, quantities identical. 64/1001 ordered typed payload parity for mixed D; same exact digest for mixed full reference and D candidate; small point comparison identical.

| workload | mode | median peak RSS KiB | CPU s | wall s |
|---|---|---:|---:|---:|
| 8192/1000 point | native | 937694 | 34.883527 | 34.875389 |
| 8192/1000 point | bounded output | 399296 | 39.392814 | 41.376535 |
| 2048/1000 mixed | corrected Union full native | 489160 | 16.395747 | 16.170585 |
| 2048/1000 mixed | D native event | 411052 | 16.245307 | 16.049243 |
| 2048/1000 mixed | D spill | 390582 | 15.072809 | 14.872392 |
| 2048/1000 mixed | bounded output | 350240 | 18.334672 | 18.535128 |

Point target PASS: 57.42% peak RSS reduction, CPU +12.93%, wall +18.64%, 286,433,280 bytes SQLite, two fresh workers per mode. All four point workers same digest f17639b5631b99c8303bcb14e7e5eb70da83160c83363f1cbb163fb2c35fe70c and counts 163840 impact rows, 122910 measures, 252538 quantities, 744 GETs. HWM individual native 937432/937956 KiB vs 399236/399356 KiB. 2048 mixed reduction 28.40% vs corrected full, 14.79% vs D native event, 10.33% vs D spill, all same digest 641fc4c3b87454640800460539ad0a62e0f02bca4fd58ce74cdedcd68d39356c. Smaller workload cannot achieve 50% with measured initial process RSS ~257000 KiB, above native-reference half 244580 KiB. Larger mixed benchmark remains in progress. No claim of 50% across all workloads or HTTP serialization / arbitrary custom integrations; output replay is available while record store lives.
