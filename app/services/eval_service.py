from app.evals.datasets import build_eval_dataset
from app.evals.metrics import resolve_no_reference_metrics
from app.evals.ragas_runner import run_ragas
from app.schemas.eval import EvalRequest
from ragas import evaluate
import inspect


async def evaluate_samples(payload: EvalRequest) -> dict:
    return await run_ragas(payload)


async def evaluate_samples_without_reference(payload: EvalRequest) -> dict:
    metrics, metric_names = resolve_no_reference_metrics(payload.metrics)
    dataset = build_eval_dataset(payload)
    maybe_result = evaluate(dataset=dataset, metrics=metrics)
    result = await maybe_result if inspect.isawaitable(maybe_result) else maybe_result
    records = result.to_pandas().to_dict(orient="records") if hasattr(result, "to_pandas") else []
    scores: dict[str, float | None] = {}
    for name in metric_names:
        values = [record.get(name) for record in records if record.get(name) is not None]
        if values:
            scores[name] = sum(float(value) for value in values) / len(values)
        else:
            scores[name] = None

    per_sample_scores = []
    for index, sample in enumerate(payload.samples):
        row = records[index] if index < len(records) else {}
        per_sample_scores.append(
            {
                "question": sample.question,
                "answer": sample.answer,
                "ground_truth": sample.ground_truth,
                "metrics": {name: row.get(name) for name in metric_names},
            }
        )

    return {"scores": scores, "per_sample_scores": per_sample_scores}
