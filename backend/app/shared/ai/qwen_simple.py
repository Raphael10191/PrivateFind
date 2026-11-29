"""Simple mode for small backup models (for example Qwen2.5-VL-3B with a 4096-token context).

The normal Qwen path sends one large prompt with a strict schema. Small models cannot follow
it reliably. In simple mode the backend asks short questions instead and builds the same
validated results from the answers. The ownership policy, matching weights and every other
rule stay the same. Simple mode is only used when the server reports a small context window,
so the normal model runs the unchanged code.
"""

import asyncio
import base64
import io
import json
import logging
import re
from typing import TYPE_CHECKING, get_args
from urllib.error import HTTPError

from PIL import Image, UnidentifiedImageError

from app.shared.ai.provider import AIError, Photo, PhotoFinding, bounded_score
from app.shared.ai.schemas import CaptureField, Extraction, ObservationState
from app.shared.vocab import Category, Color, EvidenceType

if TYPE_CHECKING:
    from app.shared.ai.qwen import QwenProvider

log = logging.getLogger("uvicorn.error")
SMALL_CONTEXT = 16384  # servers below this context size get simple mode
IMAGE_SIDE = 672  # multiple of 28 px, about 430 vision tokens per photo
MAX_TOKENS = 1024
MAX_DETAILS = 8
NEUTRAL_SCORE = 0.5
ANSWER_ERRORS = (AIError, OSError, ValueError, KeyError, IndexError, TypeError, AttributeError)

_KINDS = get_args(PhotoFinding.model_fields["kind"].annotation)
_PARTS = get_args(get_args(PhotoFinding.model_fields["part"].annotation)[0])
_PART_ALIASES = {"screen": "front", "display": "front", "rear": "back", "side": "left"}

EXTRACT_PROMPT = f"""You describe a found item for a lost-and-found service. Photos may be
rotated. Answer with one JSON object only:
{{"category": one of {", ".join(get_args(Category))},
 "color": one of {", ".join(get_args(Color))} or null,
 "brand": string or null, "model_candidates": [up to 3 likely models],
 "material": string or null,
 "description": "one or two sentences with everything visible, including screen content",
 "private_attributes": [{{"type": one of {", ".join(get_args(EvidenceType))},
   "value": "short visible detail such as wallpaper subject, sticker, crack, engraving"}}],
 "confidence": number from 0 to 1}}"""

COMPARE_PROMPT = """Rate how well each found item matches the lost item, from 0 to 1.
Answer with one JSON object only: {"scores": [one number per found item, in order]}"""

VERIFY_PROMPT = """You check an ownership claim for a lost-and-found service. Compare each
numbered detail written by the owner with the finder's photos. Photos may be rotated or upside
down. Answer with one JSON object only:
{"details": [{"number": detail number,
  "seen": "yes" if clearly visible on a photo, "no" if the photo clearly shows something
          different, "unclear" if it cannot be checked,
  "photo": photo number starting at 0,
  "where": front, back, left, right, top, bottom, inside or attachment,
  "what_you_see": "short description of the visible feature",
  "type": damage, mark, accessory, contents or common,
  "guessable": true if a stranger could guess it without seeing this item}]}
Colours, brands, product models, normal or magnetic cases and plain, black or default
wallpapers are common and guessable. Personal details are not guessable, even in short words:
clear wear or damage on a surface, a crack, a sticker, an engraving, or a wallpaper whose
subject the owner names (type contents), such as a car, people or an animal."""


def is_small(models: dict, model: str) -> bool:
    entries = [m for m in models.get("data", []) if isinstance(m, dict)]
    entry = next((m for m in entries if m.get("id") == model), entries[0] if entries else {})
    size = entry.get("max_model_len")
    return isinstance(size, int) and size < SMALL_CONTEXT


def _compact(photos: list[Photo]) -> list[dict]:
    parts = []
    for photo in photos:
        data, media_type = photo.data, photo.media_type
        try:
            with Image.open(io.BytesIO(photo.data)) as img:
                img = img.convert("RGB")
                img.thumbnail((IMAGE_SIDE, IMAGE_SIDE))
                buffer = io.BytesIO()
                img.save(buffer, "JPEG", quality=80)
                data, media_type = buffer.getvalue(), "image/jpeg"
        except (UnidentifiedImageError, OSError, ValueError):
            pass
        url = f"data:{media_type};base64,{base64.b64encode(data).decode()}"
        parts.append({"type": "image_url", "image_url": {"url": url}})
    return parts


async def _ask(ai: "QwenProvider", prompt: str, photos: list[Photo], text: str) -> dict:
    content = [*_compact(photos[: ai.max_photos]), {"type": "text", "text": text}]
    body = {
        "model": ai.model,
        "messages": [{"role": "system", "content": prompt}, {"role": "user", "content": content}],
        "temperature": 0,
        "max_tokens": MAX_TOKENS,
        "response_format": {"type": "json_object"},
    }

    def call() -> dict:
        try:
            response = ai._request("POST", "/chat/completions", body)
        except HTTPError as exc:
            if exc.code != 400:
                raise
            exc.close()
            body.pop("response_format")
            response = ai._request("POST", "/chat/completions", body)
        from app.shared.ai.qwen import _json_object

        return _json_object(response["choices"][0]["message"]["content"] or "")

    return await asyncio.wait_for(asyncio.to_thread(call), timeout=ai.timeout)


def _text(value, limit: int) -> str:
    return " ".join(str(value).split())[:limit] if isinstance(value, (str, int, float)) else ""


def _flag(value) -> bool:
    return value is True or (isinstance(value, str) and value.strip().casefold() == "true")


def _index(value) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


# ---------- photo analysis (finder) ----------


async def extract_attributes(ai: "QwenProvider", photos: list[Photo], note: str) -> Extraction:
    from app.shared.ai.qwen import _clean_extraction

    try:
        raw = await _ask(ai, EXTRACT_PROMPT, photos, f"Finder's note: {note or '(none)'}")
    except ANSWER_ERRORS as exc:
        raise AIError("Qwen photo analysis failed") from exc
    raw = dict(raw) if isinstance(raw, dict) else {}
    if not isinstance(raw.get("category"), str) or not raw["category"].strip():
        raw["category"] = "other"
    for key, limit in (("brand", 50), ("model", 100), ("material", 50), ("color", 30)):
        raw[key] = _text(raw.get(key), limit) or None
    candidates = raw.get("model_candidates")
    candidates = [candidates] if isinstance(candidates, str) else candidates
    raw["model_candidates"] = list(
        dict.fromkeys(n for c in candidates or [] if (n := _text(c, 100)))
    )[:5]
    raw["less_likely_models"] = []
    observations = raw.get("observations")
    raw["observations"] = {
        key: str(state).casefold()
        for key, state in (observations.items() if isinstance(observations, dict) else [])
        if key in get_args(CaptureField) and str(state).casefold() in get_args(ObservationState)
    }
    if not isinstance(raw.get("private_attributes"), list):
        raw["private_attributes"] = []
    raw["description"] = _text(raw.get("description"), 2000)
    try:
        return _clean_extraction(raw, note)
    except ANSWER_ERRORS as exc:
        raise AIError("Qwen photo analysis failed") from exc


# ---------- text comparison (matching) ----------


async def compare_texts(ai: "QwenProvider", query: str, candidates: list[str]) -> list[float]:
    text = json.dumps({"lost": query, "found": candidates}, ensure_ascii=False)
    try:
        raw = await _ask(ai, COMPARE_PROMPT, [], text)
    except ANSWER_ERRORS as exc:
        raise AIError("Qwen text comparison failed") from exc
    values = raw.get("scores") if isinstance(raw, dict) else raw
    if not isinstance(values, list) and isinstance(raw, dict):
        values = next((entry for entry in raw.values() if isinstance(entry, list)), [])
    scores = []
    for value in (values if isinstance(values, list) else [])[: len(candidates)]:
        if isinstance(value, dict):
            value = value.get("score", value.get("similarity"))
        try:
            scores.append(bounded_score(value))
        except (AIError, TypeError, ValueError):
            scores.append(NEUTRAL_SCORE)
    return scores + [NEUTRAL_SCORE] * (len(candidates) - len(scores))


# ---------- ownership check (owner) ----------


def owner_details(description: str) -> list[str]:
    """The owner's own short statements, each an exact excerpt of the claim text."""
    pieces = re.split(r"[.!?;,:\n]|\b(?:and|but|und|aber)\b", description, flags=re.IGNORECASE)
    details = []
    for piece in pieces:
        detail = " ".join((piece or "").split())
        if len(detail) > 200:
            detail = detail[:200].rsplit(" ", 1)[0]
        if len(detail) >= 3 and detail.casefold() not in {d.casefold() for d in details}:
            details.append(detail)
    return details[:MAX_DETAILS]


def finding_for(detail: str, answer: dict, photo_count: int) -> PhotoFinding:
    """Turn one simple answer into the same finding the normal path produces."""
    seen = _text(answer.get("seen"), 20).casefold()
    kind = _text(answer.get("type"), 20).casefold()
    kind = kind if kind in _KINDS and kind != "model" else "common"
    status = {"yes": "confirmed", "no": "contradicted"}.get(seen, "unobservable")
    if status == "contradicted" and kind == "common":
        status = "unobservable"  # a small model's "no" on ordinary details is not reliable
    index = _index(answer.get("photo"))
    if index is None or not 0 <= index < photo_count:
        index = 0
    identifying = status == "confirmed" and kind != "common" and not _flag(answer.get("guessable"))
    where = _text(answer.get("where"), 20).casefold()
    where = _PART_ALIASES.get(where, where)
    seen_text = _text(answer.get("what_you_see"), 180)
    return PhotoFinding(
        quote=detail,
        kind=kind,
        status=status,
        photo_index=index if status in {"confirmed", "contradicted"} else None,
        part=where if where in _PARTS else "front",
        distinctive=identifying,
        strong=identifying,
        supports_combination=identifying,
        observation=(seen_text if len(seen_text) >= 8 else f"Visible: {detail}")[:200]
        if status == "confirmed"
        else None,
    )


async def verify_photos(
    ai: "QwenProvider", photos: list[Photo], description: str
) -> list[PhotoFinding]:
    details = owner_details(description)
    if not details:
        return []
    numbered = "\n".join(f"{number}. {detail}" for number, detail in enumerate(details, 1))
    try:
        raw = await _ask(ai, VERIFY_PROMPT, photos, f"Owner's details:\n{numbered}")
    except ANSWER_ERRORS as exc:
        raise AIError("Qwen photo verification failed") from exc
    answers = raw.get("details") if isinstance(raw, dict) else raw
    by_number: dict[int, dict] = {}
    for position, answer in enumerate(answers if isinstance(answers, list) else [], 1):
        if isinstance(answer, dict):
            by_number.setdefault(_index(answer.get("number")) or position, answer)
    count = len(photos[: ai.max_photos])
    findings = [
        finding_for(detail, by_number[number], count)
        for number, detail in enumerate(details, 1)
        if number in by_number
    ]
    log.info("[QWEN] Einfach-Modus Antwort: %s", json.dumps(raw, ensure_ascii=False)[:2000])
    for finding in findings:
        log.info(
            "[QWEN] Detail %r -> %s, %s%s",
            finding.quote,
            finding.status,
            finding.kind,
            ", zaehlt als Beweis" if finding.strong else "",
        )
    return findings
