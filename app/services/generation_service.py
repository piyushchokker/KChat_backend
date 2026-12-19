"""OpenAI chat generation with buffered streaming and cost observability."""

import logging
import math
import time
from collections.abc import AsyncGenerator, Mapping
from typing import Any

from app.core.config import get_settings
from app.observability import ObservabilityContext, current_context
from app.observability.pricing import RATE_CARD_VERSION, estimate_token_cost
from app.services.llm_service import get_openai_client

logger = logging.getLogger("uvicorn")
DEFAULT_OPENAI_MODEL = "gpt-5.4-mini"


def _field(value: object, name: str, default: object = None) -> object:
    return value.get(name, default) if isinstance(value, Mapping) else getattr(value, name, default)


def _reported_cost_usd(response: object, usage: object) -> float | None:
    for source in (usage, _field(usage, "cost_details"), _field(response, "metadata"), response):
        if source is None:
            continue
        for key in ("cost_usd", "total_cost_usd", "cost", "total_cost"):
            try:
                value = float(_field(source, key))
            except (TypeError, ValueError):
                continue
            if math.isfinite(value) and value >= 0:
                return value
    return None


def _usage(usage: object, input_text: str, output_text: str) -> tuple[int, int, bool]:
    input_value = _field(usage, "prompt_tokens", _field(usage, "input_tokens"))
    output_value = _field(usage, "completion_tokens", _field(usage, "output_tokens"))
    has_usage = input_value is not None and output_value is not None
    try:
        input_tokens = int(input_value) if input_value is not None else max(1, (len(input_text) + 3) // 4)
    except (TypeError, ValueError):
        input_tokens, has_usage = max(1, (len(input_text) + 3) // 4), False
    try:
        output_tokens = int(output_value) if output_value is not None else max(1, (len(output_text) + 3) // 4)
    except (TypeError, ValueError):
        output_tokens, has_usage = max(1, (len(output_text) + 3) // 4), False
    return input_tokens, output_tokens, has_usage


def _model_name() -> str:
    return (get_settings().openai_llm_model or DEFAULT_OPENAI_MODEL).strip()


def _messages(user_message: str, system_message: str) -> list[dict[str, str]]:
    return [{"role": "system", "content": system_message}, {"role": "user", "content": user_message}]


def _token_limit() -> dict[str, int]:
    limit = get_settings().llm_max_tokens
    return {"max_completion_tokens": limit} if limit else {}


def _record(context: ObservabilityContext | None, *, response: object, prompt: str,
            answer: str, started: float, status: str = "ok", call_site: str) -> None:
    if context is None:
        return
    usage = getattr(response, "usage", None)
    input_tokens, output_tokens, has_usage = _usage(usage, prompt, answer)
    model = str(_field(response, "model") or _model_name())
    provider_cost = _reported_cost_usd(response, usage)
    cost = provider_cost if provider_cost is not None else estimate_token_cost(
        "openai", model, input_tokens, output_tokens
    )
    context.record(
        "llm.answer_generation", started=started, status=status, provider="openai", model=model,
        input_tokens=input_tokens, output_tokens=output_tokens, cost_usd=cost,
        cost_status=("measured" if provider_cost is not None else "estimated") if cost is not None else "unknown",
        rate_card_version=RATE_CARD_VERSION,
        token_estimation="provider_usage" if has_usage else "characters_divided_by_4",
        provider_reported_cost=provider_cost is not None, call_site=call_site,
    )


def _record_failure(context: ObservabilityContext | None, *, started: float, error: Exception,
                    call_site: str) -> None:
    if context:
        context.record("llm.provider_attempt", started=started, status="error", provider="openai",
                       model=_model_name(), cost_status="unknown",
                       failure_type=type(error).__name__, call_site=call_site)


async def generate_text(user_message: str,
                        system_message: str = "You are a helpful assistant.") -> str:
    """Generate a non-streamed response using OpenAI."""
    started = time.perf_counter()
    context = current_context()
    prompt = f"{system_message}\n{user_message}"
    try:
        response = await get_openai_client().chat.completions.create(
            model=_model_name(), messages=_messages(user_message, system_message), **_token_limit()
        )
        answer = response.choices[0].message.content or ""
        if not answer.strip():
            raise RuntimeError("OpenAI returned an empty completion")
        _record(context, response=response, prompt=prompt, answer=answer,
                started=started, call_site="one_shot")
        return answer
    except Exception as error:
        logger.error("OpenAI completion failed (%s)", type(error).__name__)
        _record_failure(context, started=started, error=error, call_site="one_shot")
        raise RuntimeError("The assistant is temporarily unavailable. Please try again.") from None


async def _stream_openai(user_message: str, system_message: str,
                         usage_stats: dict[str, Any]) -> AsyncGenerator[str, None]:
    stream = await get_openai_client().chat.completions.create(
        model=_model_name(), messages=_messages(user_message, system_message), stream=True,
        stream_options={"include_usage": True}, **_token_limit(),
    )
    async for chunk in stream:
        usage = getattr(chunk, "usage", None)
        if usage is not None:
            input_tokens, output_tokens, has_usage = _usage(usage, "", "")
            if has_usage:
                usage_stats["input_tokens"] = input_tokens
                usage_stats["output_tokens"] = output_tokens
            cost = _reported_cost_usd(chunk, usage)
            if cost is not None:
                usage_stats["cost_usd"] = cost
            usage_stats["model"] = str(_field(chunk, "model") or _model_name())
        if chunk.choices and chunk.choices[0].delta.content:
            yield chunk.choices[0].delta.content


async def stream_text(user_message: str,
                      system_message: str = "You are a helpful assistant.",
                      observability: ObservabilityContext | None = None) -> AsyncGenerator[str, None]:
    """Forward provider tokens immediately; retry only before any token was sent."""
    started = time.perf_counter()
    prompt = f"{system_message}\n{user_message}"
    usage_stats: dict[str, Any] = {}
    answer_parts: list[str] = []
    stream_started = time.perf_counter()
    try:
        async for token in _stream_openai(user_message, system_message, usage_stats):
            answer_parts.append(token)
            yield token
    except Exception as error:
        logger.warning("OpenAI stream failed (%s)", type(error).__name__)
        _record_failure(observability, started=stream_started, error=error, call_site="stream")
        if answer_parts:
            raise RuntimeError("The assistant stream stopped unexpectedly. Please try again.") from None

    answer = "".join(answer_parts)
    response = None
    if not answer.strip():
        one_shot_started = time.perf_counter()
        try:
            response = await get_openai_client().chat.completions.create(
                model=_model_name(), messages=_messages(user_message, system_message), **_token_limit()
            )
            answer = response.choices[0].message.content or ""
        except Exception as error:
            logger.error("OpenAI one-shot retry failed (%s)", type(error).__name__)
            _record_failure(observability, started=one_shot_started, error=error, call_site="one_shot_retry")
            raise RuntimeError("The assistant is temporarily unavailable. Please try again.") from None
        if not answer.strip():
            raise RuntimeError("The assistant is temporarily unavailable. Please try again.") from None
        _record(observability, response=response, prompt=prompt, answer=answer,
                started=one_shot_started, status="fallback", call_site="one_shot_retry")
        yield answer
    else:
        input_tokens = usage_stats.get("input_tokens", max(1, (len(prompt) + 3) // 4))
        output_tokens = usage_stats.get("output_tokens", max(1, (len(answer) + 3) // 4))
        model = usage_stats.get("model", _model_name())
        provider_cost = usage_stats.get("cost_usd")
        cost = provider_cost if provider_cost is not None else estimate_token_cost(
            "openai", model, input_tokens, output_tokens
        )
        if observability:
            observability.record(
                "llm.answer_generation", started=started, provider="openai", model=model,
                input_tokens=input_tokens, output_tokens=output_tokens, cost_usd=cost,
                cost_status=("measured" if provider_cost is not None else "estimated") if cost is not None else "unknown",
                rate_card_version=RATE_CARD_VERSION,
                token_estimation="provider_usage" if "input_tokens" in usage_stats else "characters_divided_by_4",
                provider_reported_cost=provider_cost is not None, call_site="stream",
            )

