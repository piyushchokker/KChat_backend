import argparse
import asyncio
import csv
import json
import sys
import time
from pathlib import Path
from typing import Any

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.schemas.eval import LiveEvalRequest
from app.services.live_eval_service import run_live_rag_evaluation


def _load_questions(path: Path) -> list[str]:
    if not path.exists():
        raise FileNotFoundError(f"Questions file not found: {path}")

    if path.suffix.lower() in {".json"}:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, list):
            questions = data
        elif isinstance(data, dict) and isinstance(data.get("questions"), list):
            questions = data["questions"]
        else:
            raise ValueError("JSON must be a list of questions or {'questions': [...]} format.")
        return [str(item).strip() for item in questions if str(item).strip()]

    lines = path.read_text(encoding="utf-8").splitlines()
    return [line.strip() for line in lines if line.strip()]


async def _evaluate_one(
    index: int,
    question: str,
    semaphore: asyncio.Semaphore,
    top_k: int,
    metrics: list[str],
) -> dict[str, Any]:
    async with semaphore:
        started = time.perf_counter()
        try:
            payload = LiveEvalRequest(
                question=question,
                top_k=top_k,
                metrics=metrics,
            )
            result = await run_live_rag_evaluation(payload)
            elapsed = time.perf_counter() - started
            scores = result.get("scores", {}) or {}
            return {
                "index": index,
                "question": question,
                "answer": result.get("answer", ""),
                "contexts": result.get("contexts", []),
                "scores": scores,
                "elapsed_seconds": round(elapsed, 4),
                "error": "",
            }
        except Exception as error:
            elapsed = time.perf_counter() - started
            return {
                "index": index,
                "question": question,
                "answer": "",
                "contexts": [],
                "scores": {},
                "elapsed_seconds": round(elapsed, 4),
                "error": str(error),
            }


def _flatten_row(item: dict[str, Any]) -> dict[str, Any]:
    contexts = item.get("contexts", []) or []
    scores = item.get("scores", {}) or {}
    return {
        "index": item.get("index"),
        "question": item.get("question", ""),
        "answer": item.get("answer", ""),
        "contexts_joined": " ||| ".join(contexts),
        "contexts_json": json.dumps(contexts, ensure_ascii=False),
        "response_relevancy": scores.get("response_relevancy"),
        "response_relevancy_fallback": scores.get("response_relevancy_fallback"),
        "context_precision_noref": scores.get("context_precision_noref"),
        "context_precision_proxy": scores.get("context_precision_proxy"),
        "faithfulness": scores.get("faithfulness"),
        "query_term_recall": scores.get("query_term_recall"),
        "all_scores_json": json.dumps(scores, ensure_ascii=False),
        "elapsed_seconds": item.get("elapsed_seconds"),
        "error": item.get("error", ""),
    }


async def _run(args: argparse.Namespace) -> None:
    questions = _load_questions(Path(args.questions_file))
    if not questions:
        raise ValueError("No valid questions found in input file.")

    metrics = [metric.strip() for metric in args.metrics.split(",") if metric.strip()]
    semaphore = asyncio.Semaphore(args.concurrency)
    tasks = [
        _evaluate_one(
            index=index + 1,
            question=question,
            semaphore=semaphore,
            top_k=args.top_k,
            metrics=metrics,
        )
        for index, question in enumerate(questions)
    ]

    results = await asyncio.gather(*tasks)
    results.sort(key=lambda item: item["index"])

    output_path = Path(args.output_csv)
    output_path.parent.mkdir(parents=True, exist_ok=True)

    rows = [_flatten_row(item) for item in results]
    headers = [
        "index",
        "question",
        "answer",
        "contexts_joined",
        "contexts_json",
        "response_relevancy",
        "response_relevancy_fallback",
        "context_precision_noref",
        "context_precision_proxy",
        "faithfulness",
        "query_term_recall",
        "all_scores_json",
        "elapsed_seconds",
        "error",
    ]
    with output_path.open("w", encoding="utf-8", newline="") as csv_file:
        writer = csv.DictWriter(csv_file, fieldnames=headers)
        writer.writeheader()
        writer.writerows(rows)

    total = len(rows)
    failed = sum(1 for row in rows if row.get("error"))
    print(f"Saved {total} rows to {output_path} (failed: {failed})")


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Batch live RAG evaluation runner with CSV export.",
    )
    parser.add_argument(
        "--questions-file",
        required=True,
        help="Path to .txt (one question per line) or .json (list or {questions:[...]}) file.",
    )
    parser.add_argument(
        "--output-csv",
        default="outputs/live_eval_results.csv",
        help="Where to save CSV results.",
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=10,
        help="Max concurrent evaluations (recommended 10).",
    )
    parser.add_argument(
        "--top-k",
        type=int,
        default=5,
        help="Top-k chunks to keep per question.",
    )
    parser.add_argument(
        "--metrics",
        default="answer_relevancy,context_precision,context_recall,faithfulness",
        help="Comma-separated live metrics to run.",
    )

    args = parser.parse_args()
    asyncio.run(_run(args))


if __name__ == "__main__":
    main()
