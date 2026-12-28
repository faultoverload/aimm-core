"""The batched evaluator's contract: the verdicts one request may return, and how they are read.

The model is asked for one JSON object per listing. Its answer is text, and text goes wrong:
it may wrap the JSON in prose or in a code fence, drop a listing, answer with the wrong
verdict, or return something that is not JSON at all. None of that may lose a listing: what
is missing stays missing, and is asked for again, one listing at a time.
"""

from __future__ import annotations

import json
from typing import Any, Dict

from aimm_core.batch import (
    INTEREST,
    MAYBE,
    SKIP,
    VERDICTS,
    BatchVerdict,
    build_batch_prompt,
    parse_batch_verdicts,
)

# the ids of a batch, in the order they were sent
IDS = ["peoples:LOT-1", "peoples:LOT-2", "peoples:LOT-3"]


def one(listing_id: str, verdict: str = "INTEREST", confidence: Any = 0.9) -> Dict[str, Any]:
    return {
        "listing_id": listing_id,
        "verdict": verdict,
        "confidence": confidence,
        "reasoning": "a solid tool chest",
    }


# ------------------------------------------------------------------------------- verdicts


def test_verdicts_are_the_three_of_the_contract() -> None:
    assert VERDICTS == (INTEREST, MAYBE, SKIP)


def test_verdict_fields() -> None:
    verdict = BatchVerdict(listing_id="a", verdict=INTEREST, confidence=0.5, reasoning="why")
    assert verdict.listing_id == "a"
    assert verdict.verdict == INTEREST
    assert verdict.confidence == 0.5
    assert verdict.reasoning == "why"


# ------------------------------------------------------------------------------- parsing


def test_parses_a_json_array() -> None:
    text = json.dumps([one("peoples:LOT-1"), one("peoples:LOT-2", "SKIP")])
    results = parse_batch_verdicts(text, IDS)
    assert [r.listing_id for r in results if r] == ["peoples:LOT-1", "peoples:LOT-2"]
    assert results[1] is not None
    assert results[1].verdict == SKIP  # type: ignore[union-attr]


def test_parses_one_object_per_line() -> None:
    text = "\n".join(json.dumps(one(i)) for i in IDS)
    results = parse_batch_verdicts(text, IDS)
    assert len([r for r in results if r]) == 3


def test_parses_json_wrapped_in_a_code_fence() -> None:
    text = "Here are the verdicts:\n```json\n" + json.dumps([one(i) for i in IDS]) + "\n```"
    results = parse_batch_verdicts(text, IDS)
    assert len([r for r in results if r]) == 3


def test_parses_json_wrapped_in_prose() -> None:
    text = "Sure! Here is the result: " + json.dumps([one(i) for i in IDS]) + " Hope that helps."
    results = parse_batch_verdicts(text, IDS)
    assert len([r for r in results if r]) == 3


def test_a_listing_the_model_skipped_is_missing_not_lost() -> None:
    # the model answered for the first and the third listing only
    text = json.dumps([one("peoples:LOT-1"), one("peoples:LOT-3")])
    results = parse_batch_verdicts(text, IDS)
    assert len(results) == len(IDS)  # one slot per listing asked about
    assert results[0] is not None
    assert results[1] is None  # the second listing was not answered
    assert results[2] is not None


def test_a_listing_the_model_mislabelled_is_missing() -> None:
    # an id nobody asked about is not a verdict for a listing
    text = json.dumps([one("peoples:LOT-1"), one("other:LOT-9"), one("peoples:LOT-3")])
    results = parse_batch_verdicts(text, IDS)
    assert results[1] is None
    assert results[0] is not None and results[2] is not None


def test_an_unknown_verdict_is_missing() -> None:
    text = json.dumps([one("peoples:LOT-1", "GREAT"), one("peoples:LOT-2")])
    results = parse_batch_verdicts(text, IDS)
    assert results[0] is None
    assert results[1] is not None


def test_a_verdict_in_lower_case_is_read() -> None:
    text = json.dumps([one("peoples:LOT-1", "interest")])
    results = parse_batch_verdicts(text, IDS)
    assert results[0] is not None
    assert results[0].verdict == INTEREST  # type: ignore[union-attr]


def test_a_confidence_out_of_range_is_clipped() -> None:
    text = json.dumps([one("peoples:LOT-1", "INTEREST", 4.2)])
    results = parse_batch_verdicts(text, IDS)
    assert results[0] is not None
    assert results[0].confidence == 1.0  # type: ignore[union-attr]


def test_a_missing_confidence_is_none() -> None:
    text = json.dumps([{"listing_id": "peoples:LOT-1", "verdict": "INTEREST"}])
    results = parse_batch_verdicts(text, IDS)
    assert results[0] is not None
    assert results[0].confidence is None  # type: ignore[union-attr]


def test_nothing_at_all_gives_no_verdict() -> None:
    results = parse_batch_verdicts("I am sorry, I cannot help with that.", IDS)
    assert results == [None, None, None]


def test_an_empty_answer_gives_no_verdict() -> None:
    assert parse_batch_verdicts("", IDS) == [None, None, None]


def test_broken_json_gives_no_verdict() -> None:
    assert parse_batch_verdicts('{"listing_id": "a", "verdict": ', IDS) == [None, None, None]


def test_a_repaired_json_is_read() -> None:
    # a trailing comma and a missing quote: a common mistake, worth repairing
    text = '{"listing_id": "peoples:LOT-1", "verdict": "INTEREST",}'
    results = parse_batch_verdicts(text, IDS)
    assert results[0] is not None
    assert results[0].verdict == INTEREST  # type: ignore[union-attr]


def test_an_object_without_an_array_is_read() -> None:
    text = json.dumps({"results": [one(i) for i in IDS]})
    results = parse_batch_verdicts(text, IDS)
    assert len([r for r in results if r]) == 3


def test_the_listing_id_may_be_a_number() -> None:
    text = json.dumps([{"listing_id": 42, "verdict": "INTEREST", "confidence": 1}])
    results = parse_batch_verdicts(text, ["42"])
    assert results[0] is not None
    assert results[0].listing_id == "42"  # type: ignore[union-attr]


def test_the_id_may_be_the_index_of_the_listing() -> None:
    # some models answer with the number of the listing instead of its id
    text = json.dumps([{"id": 1, "verdict": "INTEREST", "confidence": 1}])
    results = parse_batch_verdicts(text, IDS)
    assert results[0] is not None
    assert results[0].listing_id == "peoples:LOT-1"  # type: ignore[union-attr]


# ------------------------------------------------------------------------------- the prompt


def test_the_prompt_names_every_listing() -> None:
    listings = [
        {"listing_id": i, "title": f"Tool chest {i}", "description": "full of tools"} for i in IDS
    ]
    prompt = build_batch_prompt(listings, "the rules")
    for i in IDS:
        assert i in prompt
    assert "the rules" in prompt
    assert "INTEREST" in prompt and "MAYBE" in prompt and "SKIP" in prompt


def test_the_prompt_asks_for_the_listing_id_back() -> None:
    prompt = build_batch_prompt([{"listing_id": "a", "title": "t"}], "rules")
    assert "listing_id" in prompt
    assert "confidence" in prompt
    assert "reasoning" in prompt


def test_a_prompt_without_listings_is_empty() -> None:
    assert build_batch_prompt([], "rules") == ""
