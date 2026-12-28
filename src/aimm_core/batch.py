"""The contract of a batched evaluation: several listings, one request, one verdict each.

A plain aimm asks the AI about one listing at a time, which sends the whole rubric with
every listing. A batched evaluation asks about several listings at once: the rubric is sent
once, and the model answers with one verdict per listing. That is the difference between
about 1,000 tokens per listing and about 120.

This module holds what is the same for every user of the idea: the verdict's shape, the
prompt that asks for it, and how an answer is read. What a verdict means (the rules) and
what a listing is (a row of a table, a listing of a marketplace) belong to the caller; this
module only knows strings and dictionaries.

The answer is text, and text goes wrong. The reader here is forgiving on purpose: it repairs
what can be repaired, and it never loses a listing. A listing the model did not answer for
is not answered for (``None``), so the caller can ask again about that one alone.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any, Dict, List, Mapping, Optional, Sequence

__all__ = [
    "INTEREST",
    "MAYBE",
    "OPENCODE_GO_BASE_URL",
    "OPENCODE_GO_MODEL",
    "SKIP",
    "VERDICTS",
    "BatchVerdict",
    "build_batch_prompt",
    "parse_batch_verdicts",
]

# the verdicts a batched evaluation may return
INTEREST = "INTEREST"
MAYBE = "MAYBE"
SKIP = "SKIP"
VERDICTS = (INTEREST, MAYBE, SKIP)

# The OpenCode Go endpoint, the AI service of the estate-hunter hunt. It is an
# OpenAI-compatible endpoint, so it is reached through the ordinary OpenAI-compatible
# backend: an [ai.*] section with provider = "openai", this base_url and this model.
# These are the endpoint and the model the legacy app (faultoverload/estate-hunter,
# src/classifier.py) used, so that the hunt keeps talking to the same service.
OPENCODE_GO_BASE_URL = "https://opencode.ai/zen/go/v1"
OPENCODE_GO_MODEL = "deepseek-v4-pro"

# what the model is told to return; the same words in the answer of the model
FORMAT = (
    "Return one JSON object per listing, as a JSON array, in the order the listings are "
    'given: {"listing_id": "<the id of the listing>", "verdict": "INTEREST"|"MAYBE"|"SKIP", '
    '"confidence": 0.0-1.0, "reasoning": "<one sentence>"}'
)


@dataclass
class BatchVerdict:
    """What the AI concluded about one listing of a batch."""

    listing_id: str
    verdict: str
    confidence: Optional[float] = None
    reasoning: str = ""


def build_batch_prompt(listings: Sequence[Mapping[str, Any]], rules: str) -> str:
    """The prompt of a batched evaluation: the rules, and the listings to judge.

    ``listings`` are dictionaries with at least a ``listing_id``; their other keys are
    written as they are, one per line, so the model can read them. ``rules`` is what the
    verdicts mean (a rubric, a set of preferences); it is sent once for the whole batch.

    Empty when there is no listing to judge.
    """
    if not listings:
        return ""
    parts = [
        "You are a helpful assistant that rates marketplace listings for a user.",
        "",
        rules.strip(),
        "",
        "Rate each listing below. ",
        FORMAT,
        "",
    ]
    for index, listing in enumerate(listings, start=1):
        parts.append(f"--- Listing {index} ---")
        parts.append(f"listing_id: {listing.get('listing_id', '')}")
        for key, value in listing.items():
            if key == "listing_id":
                continue
            parts.append(f"{key}: {value}")
        parts.append("")
    return "\n".join(parts)


# a JSON object, however broken, that may hold one verdict
_OBJECT = re.compile(r"\{[^{}]*\}", re.DOTALL)
# a code fence around the answer
_FENCE = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL)


def _loads(text: str) -> Any:
    """The JSON in ``text``, repaired if it is nearly JSON; None if it is not."""
    try:
        return json.loads(text)
    except ValueError:
        pass
    # what models get wrong most often: a trailing comma, a missing closing quote
    repaired = re.sub(r",\s*([}\]])", r"\1", text)
    repaired = re.sub(r'"\s*,', '",', repaired)
    try:
        return json.loads(repaired)
    except ValueError:
        return None


def _verdicts_in(value: Any) -> List[Mapping[str, Any]]:
    """The verdict objects in a parsed answer: an array, or an object holding one."""
    if isinstance(value, list):
        return [x for x in value if isinstance(x, dict)]
    if isinstance(value, dict):
        for key in ("results", "verdicts", "listings", "items"):
            inner = value.get(key)
            if isinstance(inner, list):
                return [x for x in inner if isinstance(x, dict)]
        return [value]
    return []


def _read_verdict(obj: Mapping[str, Any]) -> Optional[BatchVerdict]:
    """One verdict object read, or None if it is not a verdict (no usable id or verdict)."""
    raw_id = obj.get("listing_id", obj.get("id"))
    if raw_id is None:
        return None
    listing_id = str(raw_id).strip()
    if not listing_id:
        return None
    raw_verdict = obj.get("verdict")
    if not isinstance(raw_verdict, str):
        return None
    verdict = raw_verdict.strip().upper()
    if verdict not in VERDICTS:
        return None
    confidence = obj.get("confidence")
    if isinstance(confidence, bool) or not isinstance(confidence, (int, float)):
        confidence = None
    else:
        confidence = float(confidence)
        confidence = max(0.0, min(1.0, confidence))
    reasoning = obj.get("reasoning")
    if not isinstance(reasoning, str):
        reasoning = "" if reasoning is None else str(reasoning)
    return BatchVerdict(
        listing_id=listing_id,
        verdict=verdict,
        confidence=confidence,
        reasoning=reasoning.strip(),
    )


def parse_batch_verdicts(text: str, listing_ids: Sequence[str]) -> List[Optional[BatchVerdict]]:
    """The verdicts of a batch answer, one slot per listing asked about.

    ``listing_ids`` are the ids of the listings of the batch, in the order they were sent.
    The result has one slot per listing: the verdict read for it, or None if the answer
    holds none (the model skipped it, answered for another listing, or the answer was not
    readable). A listing is never dropped from the result: the caller always knows which
    listings still need an answer.
    """
    slots: List[Optional[BatchVerdict]] = [None] * len(listing_ids)
    if not text or not text.strip() or not listing_ids:
        return slots
    objects = _verdict_objects(text)
    by_id: Dict[str, BatchVerdict] = {}
    for obj in objects:
        verdict = _read_verdict(obj)
        if verdict is None:
            continue
        # the first verdict for an id wins: a model that repeats itself is not more right
        by_id.setdefault(verdict.listing_id, verdict)
    for index, listing_id in enumerate(listing_ids):
        found = by_id.get(listing_id)
        if found is not None:
            slots[index] = found
            continue
        # some models answer with the number of the listing instead of its id
        numbered = by_id.get(str(index + 1))
        if numbered is not None:
            slots[index] = BatchVerdict(
                listing_id=listing_id,
                verdict=numbered.verdict,
                confidence=numbered.confidence,
                reasoning=numbered.reasoning,
            )
    return slots


def _verdict_objects(text: str) -> List[Mapping[str, Any]]:
    """Every object in an answer that may hold a verdict, in the order they appear."""
    found: List[Mapping[str, Any]] = []
    candidates: List[str] = []
    # the whole answer, in case it is a JSON array or an object
    candidates.append(text.strip())
    # what a code fence holds
    fenced = _FENCE.search(text)
    if fenced is not None:
        candidates.append(fenced.group(1).strip())
    for candidate in candidates:
        parsed = _loads(candidate)
        if parsed is not None:
            found.extend(_verdicts_in(parsed))
    if found:
        return found
    # nothing parsed: every object in the text, one by one
    for match in _OBJECT.finditer(text):
        parsed = _loads(match.group(0))
        if parsed is not None:
            found.extend(_verdicts_in(parsed))
    return found


def batch_usage(cost_per_1k: Mapping[str, float]) -> Dict[str, float]:
    """The cost of a batch, for a price list per 1,000 tokens.

    ``cost_per_1k`` maps "input" and "output" to a price per 1,000 tokens. The result holds
    the price of 1,000 input tokens, of 1,000 output tokens, and of one of each, so that a
    caller can add up what it spent.
    """
    input_price = float(cost_per_1k.get("input", 0.0))
    output_price = float(cost_per_1k.get("output", 0.0))
    return {
        "input_per_1k": input_price,
        "output_per_1k": output_price,
        "per_call": input_price + output_price,
    }
