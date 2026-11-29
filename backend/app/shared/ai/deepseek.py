"""DeepSeek as a hosted alternative to the self-hosted Qwen server.

DeepSeek speaks the same OpenAI-compatible API, so the Qwen provider is reused. Only three
things differ: thinking mode must be switched off, the vLLM-only option is dropped, and every
call is capped so that it can never cost more than MAX_COST_PER_CALL (worst case: peak prices,
no cache, every text character counted as one token).
"""

import logging
from urllib.parse import urlparse

from app.shared.ai.provider import AIError

log = logging.getLogger("uvicorn.error")

HOST = "api.deepseek.com"
MAX_COST_PER_CALL = 0.10  # USD
# deepseek-flash peak prices (cache miss) from api-docs.deepseek.com, November 2026.
INPUT_PRICE = 0.30 / 1_000_000
OUTPUT_PRICE = 1.20 / 1_000_000
TOKENS_PER_IMAGE = 1024  # DeepSeek's upper limit per image
MIN_OUTPUT_TOKENS = 512


def is_deepseek(base_url: str) -> bool:
    return urlparse(base_url).hostname == HOST


def _max_input_tokens(body: dict) -> int:
    tokens = 0
    for message in body["messages"]:
        content = message["content"]
        parts = [{"type": "text", "text": content}] if isinstance(content, str) else content
        for part in parts:
            if part.get("type") == "image_url":
                tokens += TOKENS_PER_IMAGE
            else:
                tokens += len(part.get("text", ""))
    return tokens


def prepare(body: dict) -> None:
    """Adjust a chat request for DeepSeek and enforce the cost limit before sending it."""
    body.pop("chat_template_kwargs", None)
    body["thinking"] = {"type": "disabled"}
    budget = MAX_COST_PER_CALL - _max_input_tokens(body) * INPUT_PRICE
    allowed = int(budget / OUTPUT_PRICE)
    if allowed < MIN_OUTPUT_TOKENS:
        raise AIError(f"DeepSeek call would exceed ${MAX_COST_PER_CALL:.2f}")
    body["max_tokens"] = min(body["max_tokens"], allowed)


def cost(response: dict) -> float:
    usage = response.get("usage") or {}
    return (
        usage.get("prompt_tokens", 0) * INPUT_PRICE
        + usage.get("completion_tokens", 0) * OUTPUT_PRICE
    )


def log_usage(response: dict) -> None:
    usage = response.get("usage") or {}
    log.info(
        "[DEEPSEEK] %s in / %s out Tokens, hoechstens $%.4f",
        usage.get("prompt_tokens", "?"),
        usage.get("completion_tokens", "?"),
        cost(response),
    )
