from fastapi import APIRouter, Depends, HTTPException, status
import logging

from app.schemas.eval import EvalRequest, EvalResponse, LiveEvalRequest, LiveEvalResponse
from app.services.auth_service import get_authenticated_user_id, verify_supabase_user
from app.services.authorization import require_app_actor
from app.services.rate_limit import enforce_rate_limit
from app.core.config import settings


router = APIRouter()
logger = logging.getLogger(__name__)


@router.post("/run", response_model=EvalResponse, status_code=status.HTTP_200_OK)
async def run_evaluation(payload: EvalRequest, _auth_user: dict = Depends(verify_supabase_user)):
    await require_app_actor(_auth_user, roles={"admin"})
    await enforce_rate_limit(get_authenticated_user_id(_auth_user), action="eval",
                             limit=settings.eval_rate_limit_per_admin,
                             window_seconds=settings.eval_rate_limit_window_seconds)
    try:
        from app.evals.metrics import SUPPORTED_METRIC_FACTORIES, normalize_metric_name
        from app.services.eval_service import evaluate_samples

        requested_metrics = [normalize_metric_name(metric) for metric in (payload.metrics or [])]
        if payload.metrics is not None:
            supported_metrics = set(SUPPORTED_METRIC_FACTORIES.keys()).union({"query_term_recall"})
            invalid_metrics = [metric for metric in requested_metrics if metric not in supported_metrics]
            if invalid_metrics and not any(metric in supported_metrics for metric in requested_metrics):
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=(
                        "No supported metrics requested. Supported metrics: "
                        + ", ".join(sorted(supported_metrics))
                    ),
                )
        needs_reference = any(
            metric in {"context_recall", "context_precision", "context_entities_recall", "noise_sensitivity"}
            for metric in requested_metrics
        )
        if needs_reference and any(not sample.ground_truth for sample in payload.samples):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "context_recall/context_precision/context_entities_recall/noise_sensitivity "
                    "require ground_truth for every sample."
                ),
            )

        result = await evaluate_samples(payload)
        return EvalResponse(
            status="success",
            total_samples=len(payload.samples),
            scores=result.get("scores"),
            per_sample_scores=result.get("per_sample_scores", []),
        )

    except HTTPException:
        raise
    except Exception as error:
        logger.exception("Evaluation request failed (%s)", type(error).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Evaluation failed",
        )


@router.post("/live", response_model=LiveEvalResponse, status_code=status.HTTP_200_OK)
async def run_live_evaluation(payload: LiveEvalRequest, _auth_user: dict = Depends(verify_supabase_user)):
    await require_app_actor(_auth_user, roles={"admin"})
    await enforce_rate_limit(get_authenticated_user_id(_auth_user), action="eval",
                             limit=settings.eval_rate_limit_per_admin,
                             window_seconds=settings.eval_rate_limit_window_seconds)
    try:
        from app.evals.metrics import normalize_metric_name
        from app.services.live_eval_service import run_live_rag_evaluation

        requested_metrics = [normalize_metric_name(metric) for metric in (payload.metrics or [])]
        needs_reference = any(metric in {"context_entities_recall", "noise_sensitivity"} for metric in requested_metrics)
        if needs_reference:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    "Live evaluation does not use ground_truth. "
                    "Unsupported without ground_truth: context_entities_recall, noise_sensitivity."
                ),
            )

        result = await run_live_rag_evaluation(payload)
        return LiveEvalResponse(
            status="success",
            question=result["question"],
            answer=result["answer"],
            contexts=result["contexts"],
            scores=result.get("scores", {}),
            per_sample_scores=result.get("per_sample_scores", []),
        )
    except HTTPException:
        raise
    except Exception as error:
        logger.exception("Live evaluation request failed (%s)", type(error).__name__)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="Live evaluation failed",
        )
