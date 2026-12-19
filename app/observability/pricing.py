"""Versioned public list-price estimates (USD per 1M tokens)."""

RATE_CARD_VERSION = "2026-12-15-public-list-rates-v2"

# Public standard rates per 1M tokens, verified 2026-12-15 against:
# OpenAI https://developers.openai.com/api/docs/pricing
# Voyage https://docs.voyageai.com/docs/pricing
# TypeSafe Jev https://typesafe.ai/pricing
# OpenRouter Jev https://openrouter.ai/~typesafe/jev-latest
# The app cannot observe account credits/free quotas, regional premiums, or invoices.
TOKEN_RATES_USD_PER_MILLION: dict[tuple[str, str], tuple[float, float]] = {
    ("openai", "gpt-5.4-mini"): (0.75, 4.50),
    ("openai", "text-embedding-3-large"): (0.13, 0.0),
    ("openai", "text-embedding-3-small"): (0.02, 0.0),
    ("voyage", "rerank-2.5-lite"): (0.02, 0.0),
    ("typesafe", "jev-latest"): (0.042, 0.0),
    ("typesafe", "jev"): (0.042, 0.0),
    ("openrouter", "~typesafe/jev-latest"): (0.042, 0.0),
    ("openrouter", "typesafe/jev"): (0.042, 0.0),
}


def estimate_token_cost(provider: str, model: str, input_tokens: int,
                        output_tokens: int) -> float | None:
    rates = TOKEN_RATES_USD_PER_MILLION.get((provider, model))
    if rates is None:
        # Some providers return a dated model snapshot even when the request used
        # a stable alias. Use the matching alias rate and keep the exact model name
        # on the event for auditability.
        aliases = [name for (vendor, name) in TOKEN_RATES_USD_PER_MILLION
                   if vendor == provider and model.startswith(f"{name}-")]
        if aliases:
            alias = max(aliases, key=len)
            rates = TOKEN_RATES_USD_PER_MILLION[(provider, alias)]
    if rates is None:
        return None
    return (input_tokens * rates[0] + output_tokens * rates[1]) / 1_000_000
