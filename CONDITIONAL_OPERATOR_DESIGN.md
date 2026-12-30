# Conditional operators: a what-if execution architecture

Baseline os-climate/physrisk a3942eed6b20147cf00b39d0b44f5f75006894b2. Research only; not a proposed production patch.

## Invariant and factorization

Native configuration-based CDF acute model interpolates a shared curve's pillar CDFs at each asset's hazard edges. For hazard bin probability p_i, it averages adjacent edge CDFs, differences neighboring impact CDF values, then contracts with p. Let F be pillar CDFs, L be the sparse two-pillar edge interpolation operator, A be adjacent-edge averaging, D be impact differencing. Native output is p^T A L F D. Associativity permits (p^T A L)(F D). Neither the edge/interpolation tensor nor the full conditional matrix is necessary when the requested output is only the marginal impact distribution. Same curve identity + semantics is essential, same hazard edge values are NOT necessary. Preserve native extrapolation and degenerate/nonfinite fallback; never reinterpret missing as zero. Float64 numerical equivalence, not bitwise equivalence.

Let B = chunk rows, H = hazard bins, K = curve pillars, M = impact bins. Native dense batched temporary scales O(B H M); projected operator O(B(H + K + M) + K M). Scalar native may already stream one asset at a time, hence full process RSS may be similar or even higher with a large projected batch. The dense-versus-projected control isolates the algebraic saving beyond Python dispatch. For mean-only outputs, additionally contract F D with impact bin midpoints once (future test). Full requested vulnerability details require explicit native materialization.

## Execution boundary and extensibility

1. Model selection is already per asset once in kernel.impact.calculate_impacts; don't duplicate this. Current ConfigBasedImpactFunctionSelector uses asset attributes, hazard/indicator/impact type; configured acute invokes selection again per distribution and parameter model also per data request. Future design: explicit resolved immutable model+curve handle per request, not uncontrolled cross-call cache. Do not assume custom selector/model purity.
2. Build demand plan by exact requested scenario/year, compatible source selection and buffer; retain fallback ownership and missing status. Sparse read study proves workload reductions conditional on chunk locality.
3. Model-specific preprocessing (units, protection, monotonic repair, historical requests) continues to determine valid hazard edges. Only then lower to typed operators; deterministic = mapping/identity, CDF = projection, custom = native fallback. Ragged shapes can be grouped or using offsets, never padded into scientifically different bins.
4. For exact marginal distributions apply compatible operator in bounded batches; for details route to native; for portfolio simulations preserve event identity and correlation semantics and random-number contract. A probability marginal is not a replacement for correlated samples.
5. Requested product determines lifetime: retain only requested final output; preserve provenance/metadata and distinguish missing, unsupported, exception. #665 TailStore is independent, complementary output-side work, not reason to abandon this alternative execution design.

## Falsification

Native CDF and configured acute model, multiple curves, distinct and repeated hazard edges, beta and explicit CDF, nonmonotonic native repair, nonfinite fallback, probability mass <1, extrapolation. Synthetic independent processes, identical generated inputs, 32768 rows per run, two batch widths. Native regression is upstream unchanged; not full proposed pipeline regression. Do not infer whole-repo speedup or real portfolio curve frequency. No upstream/staging changes.
