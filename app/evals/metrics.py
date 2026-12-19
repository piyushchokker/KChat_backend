from typing import Callable

from ragas.metrics import Faithfulness

try:
    from ragas.metrics import ResponseRelevancy as ResponseRelevancyMetric
except ImportError:
    from ragas.metrics import AnswerRelevancy as ResponseRelevancyMetric

try:
    from ragas.metrics import LLMContextRecall as ContextRecallMetric
except ImportError:
    from ragas.metrics.collections import ContextRecall as ContextRecallMetric

try:
    from ragas.metrics import LLMContextPrecisionWithReference as ContextPrecisionMetric
except ImportError:
    from ragas.metrics.collections import ContextPrecision as ContextPrecisionMetric

try:
    from ragas.metrics import LLMContextPrecisionWithoutReference as ContextPrecisionNoRefMetric
except ImportError:
    ContextPrecisionNoRefMetric = None
try:
    from ragas.metrics import ContextEntityRecall as ContextEntityRecallMetric
except ImportError:
    try:
        from ragas.metrics import ContextEntitiesRecall as ContextEntityRecallMetric
    except ImportError:
        ContextEntityRecallMetric = None
try:
    from ragas.metrics import NoiseSensitivity as NoiseSensitivityMetric
except ImportError:
    try:
        from ragas.metrics import NoiseSensitivityRelevant as NoiseSensitivityMetric
    except ImportError:
        NoiseSensitivityMetric = None

SUPPORTED_METRIC_FACTORIES: dict[str, Callable[[], object]] = {
    "context_recall": ContextRecallMetric,
    "context_precision": ContextPrecisionMetric,
    "faithfulness": Faithfulness,
    "response_relevancy": ResponseRelevancyMetric,
}

if ContextPrecisionNoRefMetric is not None:
    SUPPORTED_METRIC_FACTORIES["context_precision_noref"] = ContextPrecisionNoRefMetric
if ContextEntityRecallMetric is not None:
    SUPPORTED_METRIC_FACTORIES["context_entities_recall"] = ContextEntityRecallMetric
if NoiseSensitivityMetric is not None:
    SUPPORTED_METRIC_FACTORIES["noise_sensitivity"] = NoiseSensitivityMetric


NO_REFERENCE_DEFAULT_METRICS = [
    "faithfulness",
    "response_relevancy",
    "context_precision_noref",
    "query_term_recall",
]


METRIC_ALIASES = {
    "answer_relevancy": "response_relevancy",
    "response_relevancy": "response_relevancy",
    "answer_relevance": "response_relevancy",
    "answer_relevancy_score": "response_relevancy",
}


def normalize_metric_name(metric_name: str) -> str:
    normalized = metric_name.strip().lower().replace(" ", "_")
    return METRIC_ALIASES.get(normalized, normalized)


def resolve_metrics(metric_names: list[str] | None) -> tuple[list[object], list[str]]:
    requested = metric_names or list(SUPPORTED_METRIC_FACTORIES.keys())

    metrics: list[object] = []
    metric_keys: list[str] = []

    for raw_name in requested:
        metric_name = normalize_metric_name(raw_name)
        if metric_name not in SUPPORTED_METRIC_FACTORIES:
            continue
        metrics.append(SUPPORTED_METRIC_FACTORIES[metric_name]())
        metric_keys.append(metric_name)

    if not metrics:
        raise ValueError(
            f"No supported metrics requested. Supported metrics: {', '.join(SUPPORTED_METRIC_FACTORIES.keys())}"
        )

    return metrics, metric_keys


def resolve_no_reference_metrics(metric_names: list[str] | None) -> tuple[list[object], list[str]]:
    requested = metric_names or NO_REFERENCE_DEFAULT_METRICS
    filtered = [normalize_metric_name(name) for name in requested]
    filtered = [name for name in filtered if name not in {"context_recall", "context_entities_recall", "noise_sensitivity", "query_term_recall"}]
    return resolve_metrics(filtered)
