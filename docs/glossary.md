# Glossary

Terms used across Horizon's product, code and documentation, with the Portuguese (PT-BR) term used in the UI.

| Term | PT-BR | Definition |
|---|---|---|
| **Horizon** | Horizon | Working codename of the product |
| Active series | Série ativa | A forecast-level combination with demand in the last 24 months or an open forecast; the pricing value metric |
| ABC / XYZ | Curva ABC / XYZ | Segmentation by value share (ABC) and by forecastability (XYZ) |
| ADI / CV² | ADI / CV² | Average inter-demand interval and squared coefficient of variation; used to classify demand as smooth, erratic, intermittent or lumpy |
| Adjustment | Ajuste | An append-only event changing a plan measure over a scope |
| Backtest | Backtest / validação retroativa | Evaluating a model by forecasting past periods it did not see (rolling origin) |
| Bias | Viés | Systematic over- or under-forecasting: sum of errors / sum of actuals |
| Bridge Agent | Agente Bridge | Horizon's on-premise data agent (outbound-only) |
| Bucket | Período / granularidade | Time granularity of a plan: day, week, month |
| Cell | Célula | Value of a measure for a series and period (leaf) or a scope (aggregate) |
| Cell (infrastructure) | Célula (infra) | An independent copy of the production stack serving a group of tenants |
| Champion | Modelo campeão | The model (or ensemble) selected for a series by backtesting |
| Consensus forecast | Previsão de consenso | The agreed demand plan after the demand review |
| Cycle | Ciclo | One iteration of the S&OP process (usually monthly) |
| Data scope | Escopo de dados | The hierarchy nodes a user's permissions apply to |
| Decision lag | Lag de decisão | Forecast lag that matters for decisions (often the lead time); used for model selection |
| Demand sensing | Demand sensing | Short-term forecasting using recent signals (orders, POS) |
| Disaggregation | Desagregação | Spreading an aggregate change to leaf cells |
| DRP | DRP | Distribution requirements planning: transfers between locations, and what their centres buy for them |
| DQ | Qualidade de dados | Data quality checks and reports on ingested batches |
| FVA | FVA / valor agregado da previsão | Forecast Value Added: change in accuracy caused by a process step or person |
| Fill rate | Nível de atendimento (fill rate) | Share of demand served from stock |
| Forecast level | Nível de previsão | The dimension keys at which statistical forecasts are produced (for example item × location) |
| Forecast run | Execução de previsão | One immutable execution of the forecasting engine |
| Frozen snapshot | Snapshot congelado | Copy of a published plan kept to measure accuracy at lag |
| Hierarchy | Hierarquia | Tree of levels (for example SKU → brand → category) used to aggregate and plan |
| Lag | Lag / defasagem | Distance between when a forecast was made and the period it predicts |
| LGPD | LGPD | Lei Geral de Proteção de Dados, Brazil's data protection law |
| Lock | Trava | A scope whose values are protected from disaggregation |
| Measure | Medida | A layer of values in a plan (statistical, sales input, consensus…) |
| MEIO | MEIO | Multi-echelon inventory optimization |
| MinT | MinT | Minimum-trace hierarchical reconciliation |
| MOQ | Lote mínimo | Minimum order quantity |
| Pinball loss | Pinball loss | Loss function for quantile forecasts |
| Platform contract | Contrato de plataforma | The capabilities Horizon's code may assume about where it runs (Kubernetes, PostgreSQL, ClickHouse, S3 API, Temporal, OIDC, OTLP); implemented by every substrate |
| Plan version | Versão do plano | A working or published plan for a cycle |
| Quantile | Quantil | Value below which a given share of outcomes falls (p10, p50, p90…) |
| Reconciliation | Reconciliação | Making forecasts at different hierarchy levels add up |
| S&OE | S&OE | Sales & operations execution: short-term (weekly) planning |
| S&OP | S&OP | Sales & operations planning: the monthly cross-functional planning process |
| Safety stock | Estoque de segurança | Stock held to protect against demand and supply uncertainty |
| Sandbox | Sandbox | The first hosted environment: zero-cost, on OCI Always Free, synthetic data only; every merge to `main` deploys there first |
| Scenario | Cenário | A fork of a plan version with different assumptions |
| Semantic layer | Camada semântica | Governed definitions of metrics and dimensions used by the copilot and dashboards |
| Substrate | Substrato | One way of hosting the platform contract: `aws-managed` (managed AWS services) or `oci-compact` (one cluster running its own data services) |
| Series | Série | A time series at the forecast level, identified by `series_id` |
| Service level | Nível de serviço | Target probability (cycle service level) or fill rate used to set stock |
| SKU | SKU | Stock-keeping unit; an item |
| Snapshot (data) | Snapshot de dados | An immutable version of the curated data used as input to a run |
| Tenant | Cliente / tenant | One customer company in the platform |
| WAPE | WAPE | Weighted absolute percentage error: Σ\|error\| / Σ actual |
