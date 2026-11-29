import json

import pytest

from app.core.config import Settings
from app.modules.claims import policy
from app.modules.claims.service import _grounded_findings
from app.shared.ai import qwen
from app.shared.ai.provider import Photo
from app.shared.ai.qwen import QwenProvider

SMALL = {"data": [{"id": "privatefind-vision", "max_model_len": 4096}]}
LARGE = {"data": [{"id": "privatefind-vision", "max_model_len": 65536}]}
REPORT = (
    "I lost my iPhone 15 Pro outdoor. It is black and has a magnetic case. "
    "A lot of scratches on the back. My wallpaper shows a shirtless guy"
)


def response(payload):
    return {"choices": [{"message": {"content": json.dumps(payload)}}]}


@pytest.fixture(autouse=True)
def fresh_detection():
    qwen._simple_mode_cache.clear()
    yield
    qwen._simple_mode_cache.clear()


def server(monkeypatch, models, *answers):
    ai = QwenProvider(
        Settings(qwen_base_url="https://example.test/v1", qwen_model="privatefind-vision")
    )
    queue = list(answers)
    bodies = []

    def request(method, path, body=None):
        if path == "/models":
            return models
        bodies.append(body)
        return response(queue.pop(0))

    monkeypatch.setattr(ai, "_request", request)
    return ai, bodies


def wallpaper_answer(**overrides):
    answer = {"number": 5, "seen": "yes", "photo": 0, "where": "screen", "type": "mark",
              "what_you_see": "Lock screen photo of a man", "guessable": False}  # fmt: skip
    return {**answer, **overrides}


async def test_large_model_keeps_the_normal_path(monkeypatch):
    ai, bodies = server(monkeypatch, LARGE, {"findings": []})
    assert await ai.verify_photos([Photo(b"a")], REPORT) == []
    assert "Return up to" in bodies[0]["messages"][0]["content"]  # normal verification prompt
    assert bodies[0]["max_tokens"] == 4096


async def test_small_model_confirms_described_wallpaper_and_issues_pickup(monkeypatch):
    common = [
        {"number": 1, "seen": "yes", "type": "common", "guessable": True},
        {"number": 2, "seen": "yes", "type": "common", "guessable": True},
        {"number": 3, "seen": "unclear", "type": "accessory", "guessable": True},
        {
            "number": 4,
            "seen": "yes",
            "photo": 1,
            "where": "back",
            "type": "damage",
            "what_you_see": "Many scratches on the rear glass",
            "guessable": False,
        },
    ]
    ai, bodies = server(monkeypatch, SMALL, {"details": [*common, wallpaper_answer()]})
    findings = await ai.verify_photos([Photo(b"a"), Photo(b"b")], REPORT)
    assert bodies[0]["max_tokens"] == 1024
    assert (
        "5. My wallpaper shows a shirtless guy" in bodies[0]["messages"][1]["content"][-1]["text"]
    )
    grounded = _grounded_findings(REPORT, findings, 2)
    verdict = policy.assess(grounded, [], category="phone")
    assert verdict.status == "approved", verdict.reason


@pytest.mark.parametrize(
    "answer",
    [
        wallpaper_answer(guessable=True),
        wallpaper_answer(type="common"),
        wallpaper_answer(seen="unclear"),
    ],
)
async def test_small_model_does_not_approve_ordinary_or_unseen_details(monkeypatch, answer):
    ai, _ = server(monkeypatch, SMALL, {"details": [answer]})
    findings = _grounded_findings(REPORT, await ai.verify_photos([Photo(b"a")], REPORT), 1)
    assert policy.assess(findings, [], category="phone").status == "in_review"


async def test_small_model_no_only_contradicts_specific_details(monkeypatch):
    answers = [
        {"number": 2, "seen": "no", "type": "common"},
        wallpaper_answer(seen="no"),
    ]
    ai, _ = server(monkeypatch, SMALL, {"details": answers})
    findings = await ai.verify_photos([Photo(b"a")], REPORT)
    assert [f.status for f in findings] == ["unobservable", "contradicted"]


async def test_small_model_readiness_probe_and_bad_answers(monkeypatch):
    ai, _ = server(monkeypatch, SMALL, {"details": "nonsense"}, {"other": [1]})
    assert await ai.verify_photos([Photo(b"a")], "The test card is blue.") == []
    assert await ai.verify_photos([Photo(b"a")], "The test card is blue.") == []


async def test_small_model_extraction_and_comparison(monkeypatch):
    extraction = {
        "category": "Phone",
        "color": "Black",
        "brand": "Apple",
        "model_candidates": "iPhone 15 Pro",
        "description": "Black iPhone, lock screen shows a shirtless man",
        "private_attributes": [{"type": "sticker_or_mark", "value": "shirtless man wallpaper"}],
    }
    ai, bodies = server(monkeypatch, SMALL, extraction, {"scores": [0.9]})
    result = await ai.extract_attributes([Photo(b"a")], "")
    assert (result.category, result.color, result.model_candidates) == (
        "phone",
        "black",
        ["iPhone 15 Pro"],
    )
    assert [a.value for a in result.private_attributes] == ["shirtless man wallpaper"]
    assert await ai.compare_texts("black iphone", ["black phone", "umbrella"]) == [0.9, 0.5]
    assert all(body["max_tokens"] == 1024 for body in bodies)


def test_owner_details_are_exact_excerpts():
    from app.shared.ai.qwen_simple import owner_details

    details = owner_details(REPORT)
    assert details == [
        "I lost my iPhone 15 Pro outdoor",
        "It is black",
        "has a magnetic case",
        "A lot of scratches on the back",
        "My wallpaper shows a shirtless guy",
    ]
