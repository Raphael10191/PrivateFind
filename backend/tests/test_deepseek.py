import json

import pytest

from app.core.config import Settings
from app.shared.ai import deepseek, qwen
from app.shared.ai.provider import AIError, Photo
from app.shared.ai.qwen import QwenProvider


@pytest.fixture(autouse=True)
def fresh_detection():
    qwen._simple_mode_cache.clear()
    yield
    qwen._simple_mode_cache.clear()


def provider(monkeypatch, answer, usage=None):
    ai = QwenProvider(
        Settings(qwen_base_url="https://api.deepseek.com", qwen_model="deepseek-flash")
    )
    bodies = []

    def request(method, path, body=None):
        if path == "/models":
            return {"object": "list", "data": [{"id": "deepseek-flash", "object": "model"}]}
        bodies.append(body)
        message = {"content": json.dumps(answer)}
        return {"choices": [{"message": message}], "usage": usage or {}}

    monkeypatch.setattr(ai, "_request", request)
    return ai, bodies


async def test_deepseek_request_uses_normal_path_without_thinking(monkeypatch):
    usage = {"prompt_tokens": 3000, "completion_tokens": 400}
    ai, bodies = provider(monkeypatch, {"findings": []}, usage)
    assert await ai.verify_photos([Photo(b"a"), Photo(b"b")], "A car wallpaper.") == []
    [body] = bodies
    assert body["thinking"] == {"type": "disabled"}
    assert "chat_template_kwargs" not in body
    assert body["max_tokens"] == 4096
    assert "Return up to" in body["messages"][0]["content"]  # normal, not simple mode


def test_deepseek_cost_cap_limits_output_and_refuses_huge_inputs():
    def body(text, images=0, max_tokens=4096):
        content = [{"type": "image_url", "image_url": {"url": "x"}}] * images
        content.append({"type": "text", "text": text})
        return {"messages": [{"role": "user", "content": content}], "max_tokens": max_tokens}

    normal = body("x" * 20_000, images=3)
    deepseek.prepare(normal)
    worst = deepseek._max_input_tokens(normal) * deepseek.INPUT_PRICE
    assert worst + normal["max_tokens"] * deepseek.OUTPUT_PRICE <= deepseek.MAX_COST_PER_CALL
    big = body("x" * 10, max_tokens=500_000)
    deepseek.prepare(big)
    assert big["max_tokens"] * deepseek.OUTPUT_PRICE <= deepseek.MAX_COST_PER_CALL
    with pytest.raises(AIError):
        deepseek.prepare(body("x" * 400_000))


def test_deepseek_cost_of_typical_call_is_far_below_limit():
    usage = {"usage": {"prompt_tokens": 6000, "completion_tokens": 1500}}
    assert deepseek.cost(usage) < 0.01


def test_only_deepseek_host_is_detected():
    assert deepseek.is_deepseek("https://api.deepseek.com")
    assert deepseek.is_deepseek("https://api.deepseek.com/v1")
    assert not deepseek.is_deepseek("https://index-macintosh-max-textbook.trycloudflare.com/v1")
