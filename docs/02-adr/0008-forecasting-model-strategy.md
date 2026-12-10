# ADR-0008: Backtest-driven model zoo; probabilistic by default

| | |
|---|---|
| **Status** | Accepted |
| **Date** | 2026-12-09 |
| **Related** | [Forecasting engine](../01-architecture/04-forecasting-engine.md) · [Testing strategy §5](../03-engineering/testing-strategy.md#5-ml-evaluation-gates) |

## Context

B2B demand is heterogeneous: smooth fast movers, erratic items, intermittent and lumpy long tails, short-history launches. No single model wins everywhere. Customers do not trust black boxes, and inventory optimization needs uncertainty, not single numbers. Competitors describe their forecasting only in general terms ([competitive analysis](../00-product/competitive-analysis.md)).

## Decision

1. **Model zoo, not a single model:** benchmarks, statistical models (ETS, ARIMA, Theta, intermittent-demand methods) via `statsforecast`; LightGBM global models via `mlforecast`; time-series foundation models (Chronos-Bolt class) zero-shot; neural global models (`neuralforecast`) only where backtests justify their cost.
2. **Routing by demand class** (Syntetos–Boylan ADI / CV², history length, lifecycle) limits candidates to sensible ones.
3. **Rolling-origin backtesting decides**, per series where data allows and per class otherwise, with value-weighted metrics at the tenant's decision lag. Champions must beat seasonal naive or we fall back to it, and say so.
4. **Top-k ensembles** with a **stability margin** to avoid forecast churn.
5. **Probabilistic outputs** (quantiles) for every series, calibrated with conformal methods on backtest residuals.
6. **Glass box:** model choice, scores and explanations are exposed in the product and API.
7. **Release gate:** engine changes must not regress a fixed benchmark suite.

## Alternatives considered

| Option | Why not chosen |
|---|---|
| One global deep-learning model for everything | Expensive (GPU), opaque, and not reliably better on short, sparse B2B series |
| Pure statistical per-series models | Miss cross-series learning and event / driver effects that global models capture |
| Foundation models only | Strong zero-shot, but cannot use tenant-specific drivers (promotions, prices) as well as a trained global model; model risk from a single family |
| Point forecasts only | Inventory and risk features would rely on rule-of-thumb variance estimates |

## Consequences

- Positive: robust accuracy across demand types; evidence-backed claims; a natural path to adopt new models (add to the zoo, let the backtest decide).
- Negative: backtesting multiplies compute (bounded by routing and spot pricing); more code paths to test; explanation of ensembles is harder (decompose by member weight).
