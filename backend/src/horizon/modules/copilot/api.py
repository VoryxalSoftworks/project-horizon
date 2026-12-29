"""Public interface of the copilot module, the only file other modules may import.

Today it is the semantic layer (issue #135, 07-ai-copilot §2.2): `load_models` reads the definitions of
`packages/semantic-model` when the API starts, and `metrics_router` answers `POST /v1/metrics:query`. `query_metrics` is
the same without HTTP, for the copilot's tools."""

from horizon.modules.copilot.application.metrics import Answer, PlanSource, QuerySources, query_metrics
from horizon.modules.copilot.domain.model import MetricQuery, SemanticModels
from horizon.modules.copilot.http.router import metrics_router
from horizon.modules.copilot.infrastructure.definitions import InvalidDefinitions, load_models

__all__ = [
    "Answer",
    "InvalidDefinitions",
    "MetricQuery",
    "PlanSource",
    "QuerySources",
    "SemanticModels",
    "load_models",
    "metrics_router",
    "query_metrics",
]
