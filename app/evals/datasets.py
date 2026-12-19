from ragas import EvaluationDataset, SingleTurnSample

from app.schemas.eval import EvalRequest


def build_eval_dataset(payload: EvalRequest) -> EvaluationDataset:
    samples: list[SingleTurnSample] = []

    for sample in payload.samples:
        samples.append(
            SingleTurnSample(
                user_input=sample.question.strip(),
                response=sample.answer.strip(),
                retrieved_contexts=[context.strip() for context in sample.contexts if context.strip()],
                reference=(sample.ground_truth.strip() if sample.ground_truth else None),
            )
        )

    return EvaluationDataset(samples=samples)
