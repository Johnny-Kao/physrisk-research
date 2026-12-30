# PhysRisk execution architecture alignment — research decision record

## Intent

Retain the existing PhysRisk scientific/public model interfaces, while adding
an internal compiled execution layer that separates semantic decisions, data
dependencies, bounded numeric execution, and output retention. This extends
the contributor's earlier compiled-execution research rather than replacing
the maintainers' model architecture or proposing a new public framework.
This document interprets available public evidence; no maintainer endorsement
of the combined design is claimed.

## Evidence from upstream (pinned main dda6a46f1ea17c6fd5f820b5e6560a14b8826393)

| Upstream direction | Implication for internal execution architecture |
|---|---|
| [Issue #45 and Joe's design comments](https://github.com/os-climate/physrisk/issues/45) | HazardModel, VulnerabilityModel and FinancialModel are first-class independent components; custom/composite hazard models remain supported. Plan inside existing implementation boundaries, not a replacement public interface. |
| [PR #644](https://github.com/os-climate/physrisk/pull/644) | Reuse HazardResourceSelector, ScenarioYearResolver and HazardResource path generation. The resolver is also shared with image creation. Do not duplicate the scenario/temporal semantics or change image behavior. |
| [Issue #271](https://github.com/os-climate/physrisk/issues/271) | Native source CRS and NaN semantics matter; observation/missing/zero/failure are distinct policies. Preserve hazard-dependent response conversion. |
| [PR #656](https://github.com/os-climate/physrisk/pull/656) | Native async Zarr loop, metadata cache, decoding and chunk concurrency are preferred execution substrate. Do not add a competing global data cache/thread pool. |
| [PR #657](https://github.com/os-climate/physrisk/pull/657) | Per-asset vulnerability selection is the intended abstraction. Compile reusable handles only for known pure models with explicitly stable input/config lifetime. |
| [PR #663](https://github.com/os-climate/physrisk/pull/663) and [PR #665](https://github.com/os-climate/physrisk/pull/665) | Scalar event-invariant losses, tail retention and portfolio measure accumulators own output policy. Reuse them rather than implement competing stores. #665 was open at review time. |
| [PR #664 discussion](https://github.com/os-climate/physrisk/pull/664) | Joe wants correct asset geometry/buffer handling and a single coordinate selection per concrete Zarr array, with concern about geometry scaling. Common physical selection with independent reducers fits this request; tiling is a measured alternate policy only when an array-wide plan is too large. |
| [Issue #575 / PR #644](https://github.com/os-climate/physrisk/issues/575) | The documented fix cascades when a resource resolves no requested year/scenario. Native code deliberately still claims a coordinate for the batch on partial pair resolution. Request-local ownership is a different scientific contract, not a default regression fix. |

The older public meeting/roadmap work is recorded in the project opportunity
scan. The meeting archive evidence supported scaling and modularity, but
complete current minutes were unavailable; explicit PR/issue evidence above
and current source take precedence.

## Proposed connection to existing compiled-execution research

```text
Public PhysRisk HazardModel / VulnerabilityModel / FinancialModel contracts
                            |
    Request and model selection (existing selector protocols)
                            |
    Semantic plan (sampling spec, source ownership, temporal weights,
                   missing-data policy, immutable compatible model handle)
                            |
    Dependency plan (actual sample x requested pair incidence,
                     concrete source paths, raw pixel/chunk dependencies,
                     consumer counts and budget)
                            |
    Execution policies (native point/area reducers, one array selection when
                        affordable; bounded tiled reads when necessary;
                        compiled numeric operator only for proven pure models)
                            |
    Native hazard/impact/financial results, exact path/units/indices
                            |
    Existing aggregator, event stores, TailStore / portfolio measures
```

The execution plan is internal and request-scoped. No persistent caching of
mutable Asset or custom model state is implied. The earlier
[compiled-execution findings](https://github.com/Johnny-Kao/physrisk-research/blob/research/compiled-execution-20261231/COMPILED_EXECUTION_FINDINGS.md)
showed that signature caching alone is not an execution plan, and mutable
binding can become stale. Retain guarded fallback for custom/unknown models.

## Concrete integration seams in current code

- [impact.py:60–80](https://github.com/os-climate/physrisk/blob/dda6a46f1ea17c6fd5f820b5e6560a14b8826393/src/physrisk/kernel/impact.py#L60-L80) already selects vulnerability models per asset and groups by DataRequester.
- [impact.py:193–230](https://github.com/os-climate/physrisk/blob/dda6a46f1ea17c6fd5f820b5e6560a14b8826393/src/physrisk/kernel/impact.py#L193-L230) builds all model/asset/scenario/year request lists, flattens them and calls HazardModel.get_hazard_data once. This is the natural future lowering boundary for request incidence and consumer lifetime; preserve externally visible behavior and custom HazardModel dispatch.
- [hazard_model.py:210–259](https://github.com/os-climate/physrisk/blob/dda6a46f1ea17c6fd5f820b5e6560a14b8826393/src/physrisk/kernel/hazard_model.py#L210-L259) defines async primary and synchronous wrapper/custom implementation compatibility. Keep the native event loop contract intact.
- [risk.py](https://github.com/os-climate/physrisk/blob/dda6a46f1ea17c6fd5f820b5e6560a14b8826393/src/physrisk/kernel/risk.py) consumes calculate_impacts results and runs portfolio measures. Output retention remains an independent consumer concern.

## Compatibility and adoption sequence

1. **First slice: spatial sampling execution.** Introduce a typed per-request
   sampling spec behind ZarrHazardModel/CascadingHazardDataProvider; preserve
   public request and response shape, geometry/model-buffer precedence,
   native source selection, native temporal order, existing failure policy.
   Support distinct point and area reducers through the same raw dependency
   plan. No change to external API-based hazard models.
2. **Second slice: explicit source dependency planning.** Use the upstream
   resource selector/resolver and actual requested incidence. Separate
   compatibility ownership from research request-local ownership. Removing
   unrequested reads can also remove previously observable exceptions or
   inconsistent-unit failures, so exact compatibility requires an explicit
   contract or conservative fallback. Do not silently switch defaults.
3. **Third slice: bounded integrated numeric execution.** Feed hazard results
   to the earlier typed model/conditional-probability operator. Only stable,
   compatible model handles opt in; preserve native mutable/custom paths.
   Keep historical and reused inputs alive until last consumer, release
   intermediates; enforce a plan memory/work budget, not just I/O threads.
4. **Fourth slice: output policy.** Reuse the maintainers' scalar/tail/streamed
   portfolio machinery, retain details and correlated simulation when asked.
   Do not combine unrelated PRs or claim a new storage design.

## Scientific decisions to keep separate

- Asset physical footprint vs model-defined sampling area. Preserve existing
  precedence until the WRI method and other models have been reviewed.
- Regional clipping vs periodic global rasters; ambiguous unsplit antimeridian
  polygons and nonfloor area interpolation are explicit unsupported research
  boundaries. Native CRS source metadata is authoritative.
- Spatial maximum before temporal interpolation is current behavior; replacing
  the order changes numbers even when both versions are correct calculations.
- Partial-resource claim scope, independent fallback, cross-resource units,
  row-local extrapolation repair, and no-data reason are policy decisions.
- One read per concrete array is the preferred performance path. A bounded
  chunk/tile execution policy intentionally changes selection-call count but
  aims to retain one GET per physical chunk. It is not a claim of one call.

## Decision

Converge the two designs at the internal execution layer rather than replacing
the public model architecture. Use the existing provider with legacy ownership
as the conservative integration seam; request-local ownership remains an
explicit research alternative. Full shared execution across hazard retrieval,
vulnerability numeric operators and portfolio output has not yet been tested.
No Staging or Upstream modifications. Next gate: demonstrate the same plan
contract supports source semantics, bounded spatial execution and typed impact
consumers, with current native behavior as the compatibility control.
