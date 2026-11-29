"""Qwen via a vLLM server with an OpenAI-compatible API."""

import asyncio
import base64
import json
import logging
import re
from time import monotonic
from typing import get_args
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from app.core.config import Settings
from app.shared.ai import deepseek
from app.shared.ai import qwen_simple as simple
from app.shared.ai.claude import COMPARE_SYSTEM, EXTRACT_SYSTEM
from app.shared.ai.provider import (
    PHOTO_VERIFICATION_SYSTEM,
    AIError,
    Photo,
    PhotoAssessment,
    PhotoFinding,
    bounded_score,
)
from app.shared.ai.schemas import Extraction
from app.shared.vocab import Category, Color, EvidenceType, Strength, category_key

analysis_log = logging.getLogger("uvicorn.error")
RESPONSE_ERRORS = (AIError, OSError, ValueError, KeyError, IndexError, TypeError, AttributeError)
_simple_mode_cache: dict[tuple[str, str], tuple[bool, float]] = {}

# Keep examples short and based on visible features from manufacturer references.
# Apple: support.apple.com/en-us/108044, /109525, /108056, /108043, /102767.
# Samsung: design.samsung.com/global/contents/galaxy-s25/.
EXTRACT_HINT = """
Visual references (examples, never an exhaustive list or a substitute for visible evidence):
- iPhone: a diagonal dual-camera layout alone can fit iPhone 13, iPhone 14 or iPhone 15
  variants. If visible, use the camera arrangement, screen cutout and charging port together.
  The base iPhone 14 uses Lightning and a notch. The base iPhone 15 uses USB-C and Dynamic
  Island. Use these clues only for the relevant variants. iPhone 17 Pro and iPhone 18 Pro
  share a wide rear camera plateau. That shape alone cannot separate them.
- Samsung Galaxy: three vertical cameras recur across Galaxy S generations, including S24
  and S25. Compare the full rear layout, sensor and flash positions, and any readable model
  code. Check for other Galaxy families before assuming it belongs to the S series.
- AirPods and similar earbuds: assess the earbuds and charging case separately. The port
  can identify a case variant. A closed case cannot establish which earbuds are inside.
  A readable model code on an earbud can help identify the earbud itself.
- Smartwatches: compare the crown and buttons, sensor layout and readable rear markings.
  A replaceable band, watch face or case size alone cannot establish a generation.
- Tablets and laptops: use visible ports, camera position, chassis layout and readable
  model markings. Similar chassis can span generations. Do not infer the chip or year.

Return one JSON object with category, color, brand, model, model_candidates (up to five),
less_likely_models (up to three), material, observations, public_summary, description,
private_attributes and confidence. Values for observations are observed, estimated or
unreadable. Each private attribute has type, value, strength and confidence.
Use strong, distinctive or generic for strength. Use a JSON number from 0 to 1 for every
confidence value. Use short, concrete values in English."""

COMPARE_HINT = """
Return JSON with a "scores" list containing one number per candidate, in order."""


def _json_object(content: str) -> dict:
    content = re.sub(r"<think>.*?</think>", "", content, flags=re.S)
    start, end = content.find("{"), content.rfind("}")
    if start < 0 or end < start:
        raise AIError("Qwen returned no JSON object")
    return json.loads(content[start : end + 1])


def _extraction_confidence(value) -> float:
    try:
        return bounded_score(value)
    except (AIError, TypeError, ValueError):
        return 0.0


def _clean_extraction(raw: dict, note: str) -> Extraction:
    if not isinstance(raw, dict) or not isinstance(raw.get("category"), str):
        raise AIError("Qwen extraction returned no category")
    category = category_key(raw["category"])
    if category not in get_args(Category):
        category = "other"
    color = str(raw.get("color") or "").lower()
    attributes = []
    for attr in raw.get("private_attributes") or []:
        if not isinstance(attr, dict) or not (value := str(attr.get("value") or "").strip()):
            continue
        kind = str(attr.get("type") or "other").lower()
        strength = str(attr.get("strength") or "generic").lower()
        attributes.append(
            {
                "type": kind if kind in get_args(EvidenceType) else "other",
                "value": value[:200],
                "strength": strength if strength in get_args(Strength) else "generic",
                "confidence": _extraction_confidence(attr.get("confidence", 0.6)),
            }
        )
    extraction = Extraction.model_validate(
        {
            "category": category,
            "color": color if color in get_args(Color) else None,
            "brand": str(raw["brand"])[:50] if raw.get("brand") else None,
            "model": str(raw["model"])[:100] if raw.get("model") else None,
            "material": str(raw["material"])[:50] if raw.get("material") else None,
            "model_candidates": raw.get("model_candidates") or [],
            "less_likely_models": raw.get("less_likely_models") or [],
            "observations": raw.get("observations", {}),
            "public_summary": category,
            "description": str(raw.get("description") or note or category),
            "private_attributes": attributes,
            "confidence": _extraction_confidence(raw.get("confidence", 0.6)),
        }
    )
    state = extraction.observations.get("model")
    if extraction.model is not None and state != "observed":
        candidates = extraction.model_candidates
        if state != "unreadable" and not (candidates or extraction.less_likely_models):
            candidates = [extraction.model]
        return extraction.model_copy(update={"model": None, "model_candidates": candidates})
    return extraction


class QwenProvider:
    def __init__(self, settings: Settings):
        self.base_url = settings.qwen_base_url.rstrip("/")
        self.api_key = settings.qwen_api_key.get_secret_value()
        self.model = settings.qwen_model
        self.timeout = settings.qwen_timeout
        self.max_photos = settings.max_photos
        self.log_analysis = settings.qwen_log_analysis

    def _request(self, method: str, path: str, body: dict | None = None) -> dict:
        if not self.base_url:
            raise AIError("QWEN_BASE_URL is missing")
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        request = Request(
            self.base_url + path,
            data=json.dumps(body).encode() if body is not None else None,
            method=method,
            headers=headers,
        )
        opener = build_opener(ProxyHandler({}))
        with opener.open(request, timeout=self.timeout) as response:
            return json.load(response)

    def _chat_sync(self, system: str, content: list[dict]) -> dict:
        if not self.model:
            self.model = self._request("GET", "/models")["data"][0]["id"]
        body = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": content},
            ],
            "temperature": 0,
            "max_tokens": 4096,
            "response_format": {"type": "json_object"},
            "chat_template_kwargs": {"enable_thinking": False},
        }
        hosted = deepseek.is_deepseek(self.base_url)
        if hosted:
            deepseek.prepare(body)
        try:
            response = self._request("POST", "/chat/completions", body)
        except HTTPError as exc:
            if exc.code != 400:
                raise
            exc.close()
            # Older vLLM servers may reject these structured-output options.
            body.pop("response_format")
            body.pop("chat_template_kwargs", None)
            response = self._request("POST", "/chat/completions", body)
        if hosted:
            deepseek.log_usage(response)
        return _json_object(response["choices"][0]["message"]["content"] or "")

    async def _chat(self, system: str, content: list[dict]) -> dict:
        return await asyncio.wait_for(
            asyncio.to_thread(self._chat_sync, system, content), timeout=self.timeout
        )

    def _images(self, photos: list[Photo]) -> list[dict]:
        return [
            {
                "type": "image_url",
                "image_url": {
                    "url": f"data:{photo.media_type};base64,{base64.b64encode(photo.data).decode()}"
                },
            }
            for photo in photos[: self.max_photos]
        ]

    async def _simple_mode(self) -> bool:
        """True while the server runs a small backup model; see qwen_simple."""
        if not self.base_url:
            return False
        key = (self.base_url, self.model)
        cached = _simple_mode_cache.get(key)
        if cached and cached[1] > monotonic():
            return cached[0]
        try:
            models = await asyncio.wait_for(
                asyncio.to_thread(self._request, "GET", "/models"), timeout=self.timeout
            )
            if not self.model:
                self.model = models["data"][0]["id"]
            small = simple.is_small(models, self.model)
        except RESPONSE_ERRORS:
            return False
        if small and not (cached and cached[0]):
            analysis_log.warning("[QWEN] Einfach-Modus aktiv: kleines Backup-Modell erkannt")
        _simple_mode_cache[key] = (small, monotonic() + 60)
        return small

    async def extract_attributes(self, photos: list[Photo], note: str) -> Extraction:
        if await self._simple_mode():
            return await simple.extract_attributes(self, photos, note)
        content = self._images(photos)
        content.append({"type": "text", "text": f"Finder's note: {note or '(none)'}"})
        try:
            result = _clean_extraction(
                await self._chat(EXTRACT_SYSTEM + EXTRACT_HINT, content), note
            )
        except RESPONSE_ERRORS as exc:
            raise AIError("Qwen photo analysis failed") from exc
        if self.log_analysis:
            analysis_log.info(
                "[QWEN] Bildanalyse OK (%d Fotos): %s", len(photos), result.model_dump_json()
            )
        return result

    async def verify_photos(self, photos: list[Photo], description: str) -> list[PhotoFinding]:
        if await self._simple_mode():
            return await simple.verify_photos(self, photos, description)
        content = self._images(photos)
        content.append(
            {"type": "text", "text": json.dumps({"description": description}, ensure_ascii=False)}
        )
        try:
            result = await self._chat(PHOTO_VERIFICATION_SYSTEM, content)
            return PhotoAssessment.model_validate(result).findings
        except RESPONSE_ERRORS as exc:
            raise AIError("Qwen photo verification failed") from exc

    async def compare_texts(self, query: str, candidates: list[str]) -> list[float]:
        if not candidates:
            return []
        if await self._simple_mode():
            return await simple.compare_texts(self, query, candidates)
        text = json.dumps({"lost": query, "found": candidates}, ensure_ascii=False)
        try:
            raw = await self._chat(COMPARE_SYSTEM + COMPARE_HINT, [{"type": "text", "text": text}])
            scores = [bounded_score(value) for value in raw["scores"]]
            if len(scores) != len(candidates):
                raise AIError("Qwen similarity count does not match candidates")
            return scores
        except RESPONSE_ERRORS as exc:
            raise AIError("Qwen text comparison failed") from exc
