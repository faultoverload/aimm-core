"""The refinement service: the user's corrections become a proposed change of the rules.

Nightly, the service reads the ``user_actions`` written since the last run, asks the model
for a **plan of changes** to the taste rules, and writes that plan as a
``pending_rule_changes`` row. A human applies it: the service never applies a change
itself, and it never rewrites the rules that are in force. That is the whole guardrail -
the legacy code had the same rule, and here it is the only way out of the loop.

The model is **injected**: it is anything with a ``complete(system, prompt) -> str``
method, which is what ``aimm_core.ai.AIBackend.complete`` is. The tests use a fake, so
they never touch the network.

The plan the model answers with is JSON, not YAML: a model writes a valid JSON object
far more often than it writes valid YAML, and the YAML is built by this module from the
plan, where it can be checked.
"""

from __future__ import annotations

import copy
import json
import logging
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Tuple

import yaml

from .repository import Repository

__all__ = [
    "RefinementError",
    "RefinementResult",
    "RefinementService",
    "apply_change_plan",
    "parse_change_plan",
]

logger = logging.getLogger(__name__)

# the actions that are a correction of a verdict: the input of the service
CORRECTION_ACTIONS = ("skip", "maybe", "interest", "buy", "ignore")

# the rules the service knows how to change
CHANGE_ACTIONS = (
    "add_include",
    "add_exclude",
    "remove_include",
    "remove_exclude",
    "modify_include",
    "modify_exclude",
)

# how many characters of a description are sent
DESCRIPTION_LIMIT = 300


class RefinementError(RuntimeError):
    """The refinement could not produce a plan."""


@dataclass
class RefinementResult:
    """What one run of the refinement service did."""

    corrections_found: int = 0
    proposal_saved: bool = False
    proposal_id: Optional[int] = None
    error: Optional[str] = None
    dry_run: bool = False
    proposed_yaml: str = ""
    diff_summary: str = ""
    action_ids: List[int] = field(default_factory=list)

    def as_dict(self) -> Dict[str, Any]:
        """The result as a plain dictionary, for the API and the logs."""
        return {
            "corrections_found": self.corrections_found,
            "proposal_saved": self.proposal_saved,
            "proposal_id": self.proposal_id,
            "error": self.error,
            "dry_run": self.dry_run,
            "diff_summary": self.diff_summary,
        }


# --- the prompt ------------------------------------------------------------------------------


def build_change_plan_system_prompt() -> str:
    """The system prompt: what a plan looks like and what it is for."""
    return (
        "You are an auction item taste-rule analyst. Given the corrections a user made to "
        "the AI's classifications, propose precise changes to the taste rules.\n\n"
        "Return ONLY a JSON object - no other text. The JSON format is:\n"
        "{\n"
        '  "changes": [\n'
        '    {"action": "add_include", "category": "name", "description": "what to match"},\n'
        '    {"action": "add_exclude", "category": "name", "description": "what to exclude"},\n'
        '    {"action": "remove_include", "category": "name"},\n'
        '    {"action": "remove_exclude", "category": "name"},\n'
        '    {"action": "modify_include", "category": "name", "description": "new description"},\n'
        '    {"action": "modify_exclude", "category": "name", "description": "new description"}\n'
        "  ],\n"
        '  "summary": "2-3 bullet points explaining what changed and why",\n'
        '  "affected_estimate": 42\n'
        "}\n\n"
        "GUIDELINES:\n"
        "- If the AI misclassified items the user wants as SKIP or MAYBE: add or expand "
        "include rules\n"
        "- If the AI classified items the user does not want as INTEREST or MAYBE: add or "
        "expand exclude rules\n"
        "- Be specific but do not overfit to single items - look for patterns\n"
        "- Do NOT remove existing rules unless they are clearly contradicted\n"
        "- If no clear pattern emerges, return an empty changes array and say why in the "
        "summary"
    )


def build_change_plan_user_message(
    corrections: Sequence[Dict[str, Any]], current_rules: Dict[str, Any]
) -> str:
    """The user's message: the rules in force and the corrections made against them."""
    lines = [
        "CURRENT RULES (for reference - do NOT reproduce):",
        "```yaml",
        yaml.dump(current_rules, default_flow_style=False, allow_unicode=True).strip(),
        "```",
        "",
        f"USER CORRECTIONS ({len(corrections)} items):",
        "",
    ]
    for number, correction in enumerate(corrections, 1):
        title = correction.get("title") or "(untitled)"
        description = correction.get("description") or ""
        if len(description) > DESCRIPTION_LIMIT:
            description = description[:DESCRIPTION_LIMIT] + "..."
        price = correction.get("price")
        lines.append(f"--- Correction {number} ---")
        lines.append(f"Title: {title}")
        lines.append(f"Description: {description}")
        if correction.get("image_alt_text"):
            lines.append(f"Image text: {str(correction['image_alt_text'])[:200]}")
        price_text = f"${float(price):.2f}" if price else "unknown"
        lines.append(f"Price: {price_text} | Source: {correction.get('source') or 'unknown'}")
        lines.append(f"User says: {correction.get('action') or 'unknown'}")
        lines.append("")
    lines.append("Return a JSON change plan. No other text.")
    return "\n".join(lines)


# --- the answer ------------------------------------------------------------------------------


def parse_change_plan(content: str) -> Optional[Dict[str, Any]]:
    """The plan in the model's answer, or None when there is none.

    The strategies are the legacy ones, in the same order: a plain JSON object, then one
    in a code fence, then the first ``{...}`` in the text, then YAML (models often answer
    YAML-ish), and finally the text with its markdown noise taken off. A trailing comma
    is repaired on the way.
    """
    if not content:
        return None

    text = content.strip()

    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict) and "changes" in parsed:
            return parsed
    except json.JSONDecodeError:
        pass

    # a JSON object in a code fence
    fence = re.search(r"```(?:json|yaml)?\s*\n?(.*?)\n?```", text, re.DOTALL)
    if fence:
        inner = fence.group(1).strip()
        parsed = _try_json(inner)
        if parsed is not None and "changes" in parsed:
            return parsed
        parsed = _try_yaml(inner)
        if parsed is not None and "changes" in parsed:
            return parsed

    # the first {...} in the text
    start = text.find("{")
    end = text.rfind("}")
    if start >= 0 and end > start:
        block = text[start : end + 1]
        parsed = _try_json(block)
        if parsed is not None and "changes" in parsed:
            return parsed
        parsed = _try_yaml(block)
        if parsed is not None and "changes" in parsed:
            return parsed
        parsed = _repair_json(block)
        if parsed is not None and "changes" in parsed:
            return parsed

    # the whole answer, as YAML
    parsed = _try_yaml(text)
    if parsed is not None and "changes" in parsed:
        return parsed

    # the answer with its markdown noise taken off
    stripped = _strip_markdown_noise(text)
    if stripped:
        parsed = _try_json(stripped)
        if parsed is not None and "changes" in parsed:
            return parsed
        parsed = _try_yaml(stripped)
        if parsed is not None and "changes" in parsed:
            return parsed

    return None


def _try_json(text: str) -> Optional[Dict[str, Any]]:
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _try_yaml(text: str) -> Optional[Dict[str, Any]]:
    try:
        parsed = yaml.safe_load(text)
    except yaml.YAMLError:
        return None
    return parsed if isinstance(parsed, dict) else None


def _repair_json(text: str) -> Optional[Dict[str, Any]]:
    """A JSON object with a trailing comma in it."""
    repaired = re.sub(r",\s*([}\]])", r"\1", text)
    return _try_json(repaired)


def _strip_markdown_noise(text: str) -> Optional[str]:
    """The answer with its markdown headings, emphasis and bullets taken off."""
    cleaned = re.sub(r"^#{1,6}\s+.*$", "", text, flags=re.MULTILINE)
    cleaned = re.sub(r"\*\*.*?\*\*", "", cleaned)
    cleaned = re.sub(r"`([^`]*)`", r"\1", cleaned)
    cleaned = re.sub(r"^[\s]*[-*+]\s+", "", cleaned, flags=re.MULTILINE)
    start = cleaned.find("{")
    end = cleaned.rfind("}")
    if start >= 0 and end > start:
        return cleaned[start : end + 1].strip()
    return None


# --- the rules -------------------------------------------------------------------------------


def apply_change_plan(
    current_rules: Dict[str, Any], plan: Dict[str, Any]
) -> Tuple[Optional[str], str]:
    """The rules with the plan applied, and a summary of what changed.

    The rules are **not** written anywhere by this function: the YAML it returns is a
    proposal, which a human applies. When the plan changes nothing, the proposal is
    ``None``: a plan that changes nothing is not worth a row.
    """
    changes = plan.get("changes") or []
    summary = plan.get("summary") or ""
    affected = plan.get("affected_estimate") or 0

    new_rules = copy.deepcopy(current_rules)
    preferences = new_rules.setdefault("preferences", {})
    preferences.setdefault("include", [])
    preferences.setdefault("exclude", [])

    applied: List[str] = []
    for change in changes:
        if not isinstance(change, dict):
            continue
        action = str(change.get("action", ""))
        category = str(change.get("category", ""))
        description = str(change.get("description", ""))
        if action not in CHANGE_ACTIONS or not category:
            continue

        if action in ("add_include", "add_exclude"):
            target = "include" if action == "add_include" else "exclude"
            if any(entry.get("category") == category for entry in preferences[target]):
                applied.append(f"  (dup) {target}: {category}")
                continue
            preferences[target].append({"category": category, "description": description})
            applied.append(f"+ {target}: {category}")
        elif action in ("remove_include", "remove_exclude"):
            target = "include" if action == "remove_include" else "exclude"
            before = len(preferences[target])
            preferences[target] = [
                entry for entry in preferences[target] if entry.get("category") != category
            ]
            if len(preferences[target]) < before:
                applied.append(f"- {target}: {category}")
        else:
            target = "include" if action == "modify_include" else "exclude"
            for entry in preferences[target]:
                if entry.get("category") == category:
                    entry["description"] = description
                    applied.append(f"~ {target}: {category}")
                    break

    meaningful = [line for line in applied if not line.startswith("  (dup)")]
    if not meaningful:
        return None, (
            "No changes applied - the plan was empty or all of its actions were duplicates."
        )

    try:
        new_rules["version"] = int(new_rules.get("version", 1)) + 1
    except (TypeError, ValueError):
        new_rules["version"] = 2

    rendered = yaml.dump(new_rules, default_flow_style=False, sort_keys=False, allow_unicode=True)
    try:
        yaml.safe_load(rendered)
    except yaml.YAMLError as error:
        return None, f"The generated rules are not valid YAML: {error}"

    full_summary = f"Changes ({len(applied)}):\n" + "\n".join(f"  {line}" for line in applied)
    if summary:
        full_summary += f"\n\nThe model's reading of it:\n{summary}"
    if affected:
        full_summary += f"\n\nEstimated affected: {affected} listings"
    return rendered, full_summary


# --- the service ----------------------------------------------------------------------------


class RefinementService:
    """Reads the corrections, asks the model for a plan, writes the plan as a proposal.

    The service never applies a proposal: that is a human's job, through the API. The
    only thing it writes is the ``pending_rule_changes`` row.
    """

    def __init__(self, repository: Repository, llm: Any) -> None:
        self.repository = repository
        self.llm = llm

    # --- the run ------------------------------------------------------------------------------

    def run(
        self,
        *,
        hunt_id: Optional[str] = None,
        since: Optional[float] = None,
        dry_run: bool = False,
        max_corrections: int = 200,
    ) -> RefinementResult:
        """One run of the service.

        ``since`` is the time of the last run: the actions older than it are read again.
        ``dry_run`` computes the proposal and shows it, and writes nothing.
        """
        actions = self.repository.list_user_actions(
            hunt_id=hunt_id, processed=False, since=since, limit=max_corrections
        )
        corrections = [action for action in actions if action.get("action") in CORRECTION_ACTIONS]
        if not corrections:
            return RefinementResult(corrections_found=0)

        result = RefinementResult(corrections_found=len(corrections))
        details = [self._detail_of(action) for action in corrections]

        try:
            answer = self._ask(details)
        except RefinementError as error:
            result.error = str(error)
            return result

        plan = parse_change_plan(answer)
        if plan is None:
            result.error = "the model did not answer with a change plan"
            return result

        current = self._current_rules(hunt_id)
        rendered, summary = apply_change_plan(current, plan)
        if rendered is None:
            result.error = summary
            return result

        result.diff_summary = summary
        result.proposed_yaml = rendered
        if dry_run:
            result.dry_run = True
            return result

        proposal = self.repository.add_pending_change(
            hunt_id=hunt_id,
            proposed_yaml=rendered,
            diff_summary=summary,
            affected_listings=int(plan.get("affected_estimate") or len(corrections)),
        )
        result.proposal_saved = True
        result.proposal_id = int(proposal["id"])
        result.action_ids = [int(action["id"]) for action in corrections]
        self.repository.mark_actions_processed(result.action_ids)
        return result

    # --- the parts ----------------------------------------------------------------------------

    def _ask(self, corrections: Sequence[Dict[str, Any]]) -> str:
        """The model's answer, or a refusal."""
        system = build_change_plan_system_prompt()
        message = build_change_plan_user_message(corrections, self._current_rules(None))
        try:
            answer = self.llm.complete(system, message)
        except Exception as error:  # the model is down, or says something odd
            raise RefinementError(f"the model could not be asked: {error}") from error
        if not answer or not str(answer).strip():
            raise RefinementError("the model answered with nothing")
        return str(answer)

    def _current_rules(self, hunt_id: Optional[str]) -> Dict[str, Any]:
        """The rules in force, as they are stored."""
        version = self.repository.current_rule_version()
        if hunt_id is not None:
            versions = self.repository.list_rule_versions(hunt_id=hunt_id)
        else:
            versions = self.repository.list_rule_versions()
        for entry in versions:
            if int(entry["version"]) == version:
                return _load_rules(entry.get("content") or "")
        if versions:
            return _load_rules(versions[0].get("content") or "")
        return {"version": 0, "preferences": {"include": [], "exclude": []}}

    def _detail_of(self, action: Dict[str, Any]) -> Dict[str, Any]:
        """The listing behind an action, with the action itself."""
        listing: Dict[str, Any] = {}
        listing_id = action.get("listing_id")
        if listing_id is not None:
            found = self.repository.get_listing(int(listing_id))
            if found is not None:
                listing = found
        return {
            "action": action.get("action"),
            "note": action.get("note"),
            "title": listing.get("title"),
            "description": listing.get("description"),
            "image_alt_text": listing.get("image_alt_text"),
            "price": listing.get("price"),
            "source": listing.get("source_id"),
            "url": listing.get("url"),
        }


def _load_rules(content: str) -> Dict[str, Any]:
    """The rules as they are stored, as a dictionary."""
    if not content:
        return {"version": 0, "preferences": {"include": [], "exclude": []}}
    try:
        parsed = yaml.safe_load(content)
    except yaml.YAMLError:
        return {"version": 0, "preferences": {"include": [], "exclude": []}}
    if not isinstance(parsed, dict):
        return {"version": 0, "preferences": {"include": [], "exclude": []}}
    return parsed
