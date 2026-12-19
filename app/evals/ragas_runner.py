import math
import os
import inspect
import logging
import time
from typing import Any

from ragas import evaluate
try:
    from ragas import aevaluate
except ImportError:
    aevaluate = None

from app.core.config import settings
from app.evals.datasets import build_eval_dataset
from app.evals.metrics import normalize_metric_name, resolve_metrics
from app.schemas.eval import EvalRequest
from app.observability import current_context

logger = logging.getLogger("uvicorn")


def _clean_float(value: Any) -> float | None:
    if value is None:
        return None
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        return None
    if math.isnan(numeric) or math.isinf(numeric):
        return None
    return numeric


def _to_records(result: Any) -> list[dict[str, Any]]:
    if hasattr(result, "to_pandas"):
        frame = result.to_pandas()
        return frame.to_dict(orient="records")
    return []


METRIC_RESULT_KEYS: dict[str, list[str]] = {
    "response_relevancy": ["response_relevancy", "answer_relevancy", "answer_relevance"],
    "context_precision_noref": [
        "context_precision_noref",
        "context_precision",
        "llm_context_precision_without_reference",
    ],
    "context_precision": ["context_precision", "llm_context_precision_with_reference"],
    "context_recall": ["context_recall", "llm_context_recall"],
    "faithfulness": ["faithfulness"],
    "query_term_recall": ["query_term_recall"],
}


def _normalize_key(key: str) -> str:
    return "".join(ch.lower() if ch.isalnum() else "_" for ch in key).strip("_")


def _extract_metric_value(record: dict[str, Any], metric_name: str) -> float | None:
    candidate_keys = METRIC_RESULT_KEYS.get(metric_name, [metric_name])
    for key in candidate_keys:
        value = _clean_float(record.get(key))
        if value is not None:
            return value

    normalized_record = {_normalize_key(str(key)): value for key, value in record.items()}
    normalized_candidates = [_normalize_key(key) for key in candidate_keys]
    for key in normalized_candidates:
        value = _clean_float(normalized_record.get(key))
        if value is not None:
            return value

    for key, value in normalized_record.items():
        if any(candidate in key for candidate in normalized_candidates):
            numeric = _clean_float(value)
            if numeric is not None:
                return numeric
    return None


def _aggregate_scores(metric_names: list[str], records: list[dict[str, Any]], result: Any) -> dict[str, float | None]:
    aggregate: dict[str, float | None] = {}
    for metric_name in metric_names:
        direct_value = _clean_float(getattr(result, metric_name, None))
        if direct_value is not None:
            aggregate[metric_name] = direct_value
            continue

        values = [_extract_metric_value(record, metric_name) for record in records]
        valid_values = [value for value in values if value is not None]
        if not valid_values:
            aggregate[metric_name] = None
            continue
        aggregate[metric_name] = sum(valid_values) / len(valid_values)
    return aggregate


def _tokenize(text: str) -> set[str]:
    normalized = "".join(ch.lower() if ch.isalnum() else " " for ch in (text or ""))
    return {token for token in normalized.split() if token}


def _query_term_recall(question: str, contexts: list[str]) -> float | None:
    query_tokens = _tokenize(question)
    if not query_tokens:
        return None
    context_tokens = _tokenize(" ".join(contexts))
    if not context_tokens:
        return 0.0
    overlap = query_tokens.intersection(context_tokens)
    return len(overlap) / len(query_tokens)


def _response_relevancy_fallback(question: str, answer: str) -> float | None:
    question_tokens = _tokenize(question)
    if not question_tokens:
        return None
    answer_tokens = _tokenize(answer)
    if not answer_tokens:
        return 0.0
    overlap = question_tokens.intersection(answer_tokens)
    return len(overlap) / len(question_tokens)


def _context_precision_proxy(question: str, contexts: list[str], top_n: int = 3) -> float | None:
    question_tokens = _tokenize(question)
    if not question_tokens:
        return None
    if not contexts:
        return 0.0

    head_contexts = contexts[:max(1, top_n)]
    scores: list[float] = []
    for context in head_contexts:
        context_tokens = _tokenize(context)
        if not context_tokens:
            scores.append(0.0)
            continue
        overlap = question_tokens.intersection(context_tokens)
        scores.append(len(overlap) / len(question_tokens))
    return sum(scores) / len(scores) if scores else 0.0


async def run_ragas(payload: EvalRequest) -> dict[str, Any]:
    if settings.openai_api_key and not os.environ.get("OPENAI_API_KEY"):
        os.environ["OPENAI_API_KEY"] = settings.openai_api_key

    requested = [normalize_metric_name(name) for name in (payload.metrics or []) if name and name.strip()]
    include_query_recall = "query_term_recall" in requested
    include_response_relevancy_fallback = "response_relevancy_fallback" in requested
    include_context_precision_proxy = "context_precision_proxy" in requested
    local_only_metrics = {"query_term_recall", "response_relevancy_fallback", "context_precision_proxy"}
    ragas_requested = [name for name in requested if name not in local_only_metrics]

    dataset = build_eval_dataset(payload)
    metrics: list[object] = []
    metric_names: list[str] = []
    if ragas_requested or payload.metrics is None:
        metrics, metric_names = resolve_metrics(ragas_requested or None)

    run_config = {}
    if settings.ragas_max_workers:
        run_config["max_workers"] = settings.ragas_max_workers

    records: list[dict[str, Any]] = []
    scores: dict[str, float | None] = {}
    if metrics:
        evaluation_started = time.perf_counter()
        try:
            if aevaluate is not None:
                evaluation_result = await aevaluate(
                    dataset=dataset,
                    metrics=metrics,
                    run_config=run_config or None,
                )
            else:
                maybe_result = evaluate(
                    dataset=dataset,
                    metrics=metrics,
                    run_config=run_config or None,
                )
                evaluation_result = await maybe_result if inspect.isawaitable(maybe_result) else maybe_result

            records = _to_records(evaluation_result)
            scores = _aggregate_scores(metric_names, records, evaluation_result)
            recorder = current_context()
            if recorder:
                recorder.record("evaluation.ragas", started=evaluation_started,
                    sample_count=len(payload.samples), metric_count=len(metric_names),
                    provider="openai", model="ragas_default", cost_status="unknown",
                    cost_visibility="ragas does not expose normalized token usage here")
        except Exception as error:
            recorder = current_context()
            if recorder:
                recorder.record("evaluation.ragas", started=evaluation_started, status="error",
                    sample_count=len(payload.samples), metric_count=len(metric_names),
                    provider="openai", model="ragas_default", cost_status="unknown",
                    failure_type=type(error).__name__)
            logger.exception("Ragas evaluation failed. Falling back to deterministic metrics. error=%s", str(error))
            records = []
            scores = {metric_name: None for metric_name in metric_names}
    per_sample_scores: list[dict[str, Any]] = []
    for index, sample in enumerate(payload.samples):
        record = records[index] if index < len(records) else {}
        parsed_record = {
            key: (_clean_float(value) if key in metric_names else value)
            for key, value in record.items()
        }
        per_sample_scores.append(
            {
                "question": sample.question,
                "answer": sample.answer,
                "ground_truth": sample.ground_truth,
                "metrics": {name: _extract_metric_value(parsed_record, name) for name in metric_names},
            }
        )

    if include_query_recall:
        query_recalls = [
            _query_term_recall(sample.question, sample.contexts)
            for sample in payload.samples
        ]
        valid = [value for value in query_recalls if value is not None]
        scores["query_term_recall"] = (sum(valid) / len(valid)) if valid else None
        for index, value in enumerate(query_recalls):
            per_sample_scores[index]["metrics"]["query_term_recall"] = value

    if "response_relevancy" in metric_names or include_response_relevancy_fallback:
        fallback_values: list[float] = []
        for index, sample in enumerate(payload.samples):
            key = "response_relevancy"
            current_value = per_sample_scores[index]["metrics"].get(key)
            if current_value is not None:
                fallback_values.append(float(current_value))
                continue
            fallback_value = _response_relevancy_fallback(sample.question, sample.answer)
            per_sample_scores[index]["metrics"][key] = fallback_value
            if include_response_relevancy_fallback:
                per_sample_scores[index]["metrics"]["response_relevancy_fallback"] = fallback_value
            if fallback_value is not None:
                fallback_values.append(float(fallback_value))
        if scores.get("response_relevancy") is None and "response_relevancy" in metric_names:
            scores["response_relevancy"] = (
                (sum(fallback_values) / len(fallback_values)) if fallback_values else None
            )
        if include_response_relevancy_fallback:
            scores["response_relevancy_fallback"] = (
                (sum(fallback_values) / len(fallback_values)) if fallback_values else None
            )

    if include_context_precision_proxy:
        proxy_values: list[float] = []
        for index, sample in enumerate(payload.samples):
            proxy = _context_precision_proxy(sample.question, sample.contexts)
            per_sample_scores[index]["metrics"]["context_precision_proxy"] = proxy
            if proxy is not None:
                proxy_values.append(float(proxy))
        scores["context_precision_proxy"] = (
            (sum(proxy_values) / len(proxy_values)) if proxy_values else None
        )

    return {
        "scores": scores,
        "per_sample_scores": per_sample_scores,
    }
