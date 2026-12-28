"""The refinement service: the user's corrections become a proposed change of the rules.

Nightly, the service reads the user's actions since the last run, asks the model for a plan
of changes to the taste rules, and writes that plan as a ``pending_rule_changes`` row. A
human applies it: the service never applies a change itself, and it never rewrites the
rules that are in force.

The model is injected, so the tests never touch the network.
"""

from __future__ import annotations

import sqlite3
from typing import Any, Dict, Generator, List, Optional

import pytest
import yaml

from aimm_core.estate_hunter.migrations import apply_migrations
from aimm_core.estate_hunter.refine import (
    RefinementService,
    parse_change_plan,
)
from aimm_core.estate_hunter.repository import Repository

RULES_V1 = """
version: 1
preferences:
  include:
    - category: tools
      description: power tools
  exclude:
    - category: furniture
      description: sofas and tables
"""


class FakeLLM:
    """A model that answers with a fixed text, and records what it was asked."""

    def __init__(self, answer: str = "") -> None:
        self.answer = answer
        self.calls: List[Dict[str, str]] = []

    def complete(self, system: str, prompt: str, **kwargs: Any) -> str:
        self.calls.append({"system": system, "prompt": prompt})
        return self.answer


@pytest.fixture
def conn() -> Generator[sqlite3.Connection, None, None]:
    connection = sqlite3.connect(":memory:")
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys=ON")
    apply_migrations(connection)
    yield connection
    connection.close()


@pytest.fixture
def repo(conn: sqlite3.Connection) -> Repository:
    repository = Repository(conn)
    repository.add_hunt("estate-sale", "Estate sale", tenant="estate-sale")
    repository.add_rule_version(hunt_id="estate-sale", content=RULES_V1, source="human")
    return repository


def _add_action(
    repo: Repository,
    action: str = "skip",
    listing_id: Optional[int] = None,
    processed: bool = False,
) -> int:
    return int(
        repo.add_user_action(
            hunt_id="estate-sale",
            action=action,
            listing_id=listing_id,
            processed=processed,
        )["id"]
    )


class TestTheChangePlanPrompt:
    def test_the_prompt_carries_the_corrections_and_the_current_rules(
        self, repo: Repository
    ) -> None:
        llm = FakeLLM('{"changes": [], "summary": "none"}')
        service = RefinementService(repo, llm)
        _add_action(repo, action="skip")

        service.run(hunt_id="estate-sale")

        assert len(llm.calls) == 1
        prompt = llm.calls[0]["prompt"]
        assert "power tools" in prompt  # the current rules
        assert "skip" in prompt  # the correction
        assert "JSON" in llm.calls[0]["system"]

    def test_the_rules_of_the_hunt_are_the_ones_shown(self, repo: Repository) -> None:
        llm = FakeLLM('{"changes": [], "summary": "none"}')
        service = RefinementService(repo, llm)
        _add_action(repo, action="skip")

        service.run(hunt_id="estate-sale")

        assert "sofas and tables" in llm.calls[0]["prompt"]


class TestTheProposal:
    def test_a_proposal_is_written_and_the_actions_are_marked(self, repo: Repository) -> None:
        plan = {
            "changes": [
                {
                    "action": "add_include",
                    "category": "kitchen",
                    "description": "small kitchen appliances",
                }
            ],
            "summary": "the user wants small kitchen appliances",
            "affected_estimate": 12,
        }
        llm = FakeLLM(yaml.dump(plan).replace("changes:", '"changes":'))  # not JSON
        service = RefinementService(repo, llm)
        action_id = _add_action(repo, action="skip")

        result = service.run(hunt_id="estate-sale")

        assert result.proposal_saved is True
        assert result.proposal_id is not None

        proposals = repo.list_pending_changes(hunt_id="estate-sale")
        assert len(proposals) == 1
        assert proposals[0]["status"] == "pending"

        # the actions the proposal was built from are marked as read
        assert repo.list_user_actions(processed=False) == []
        assert repo.list_user_actions(processed=True)[0]["id"] == action_id

    def test_the_proposal_is_never_applied_automatically(self, repo: Repository) -> None:
        llm = FakeLLM(
            '{"changes": [{"action": "add_include", "category": "kitchen",'
            ' "description": "appliances"}], "summary": "x"}'
        )
        service = RefinementService(repo, llm)
        _add_action(repo, action="skip")

        service.run(hunt_id="estate-sale")

        # the rules in force are untouched: the proposal waits for a human
        current = repo.get_rule_version(repo.current_rule_version())
        assert current is not None
        assert current["content"] == RULES_V1
        assert repo.list_rule_versions()[0]["source"] == "human"

    def test_the_proposed_rules_carry_the_new_rule(self, repo: Repository) -> None:
        llm = FakeLLM(
            '{"changes": [{"action": "add_include", "category": "kitchen",'
            ' "description": "appliances"}], "summary": "x"}'
        )
        service = RefinementService(repo, llm)
        _add_action(repo, action="skip")

        service.run(hunt_id="estate-sale")

        proposal = repo.list_pending_changes()[0]
        rules = yaml.safe_load(proposal["proposed_yaml"])
        categories = [entry["category"] for entry in rules["preferences"]["include"]]
        assert "kitchen" in categories
        assert "tools" in categories  # the old rule is kept
        assert rules["version"] == 2  # the version is bumped

    def test_the_summary_says_what_changed(self, repo: Repository) -> None:
        llm = FakeLLM(
            '{"changes": [{"action": "add_include", "category": "kitchen",'
            ' "description": "appliances"}], "summary": "the user wants appliances"}'
        )
        service = RefinementService(repo, llm)
        _add_action(repo, action="skip")

        service.run(hunt_id="estate-sale")

        summary = repo.list_pending_changes()[0]["diff_summary"]
        assert "kitchen" in summary
        assert "the user wants appliances" in summary


class TestWhatIsRead:
    def test_only_the_actions_that_were_not_read_are_read(self, repo: Repository) -> None:
        llm = FakeLLM(
            '{"changes": [{"action": "add_include", "category": "kitchen",'
            ' "description": "a"}], "summary": "x"}'
        )
        service = RefinementService(repo, llm)
        _add_action(repo, action="skip", processed=True)
        _add_action(repo, action="interest")

        service.run(hunt_id="estate-sale")

        prompt = llm.calls[0]["prompt"]
        assert prompt.count("--- Correction") == 1

    def test_the_actions_since_the_last_run_are_read(self, repo: Repository) -> None:
        llm = FakeLLM(
            '{"changes": [{"action": "add_include", "category": "kitchen",'
            ' "description": "a"}], "summary": "x"}'
        )
        service = RefinementService(repo, llm)
        _add_action(repo, action="skip")

        service.run(hunt_id="estate-sale", since=0)

        assert llm.calls  # the run read the action

    def test_nothing_to_do_makes_no_call(self, repo: Repository) -> None:
        llm = FakeLLM('{"changes": [], "summary": "none"}')
        service = RefinementService(repo, llm)

        result = service.run(hunt_id="estate-sale")

        assert llm.calls == []
        assert result.proposal_saved is False
        assert result.corrections_found == 0
        assert result.error is None


class TestTheDryRun:
    def test_the_dry_run_writes_nothing(self, repo: Repository) -> None:
        llm = FakeLLM(
            '{"changes": [{"action": "add_include", "category": "kitchen",'
            ' "description": "a"}], "summary": "x"}'
        )
        service = RefinementService(repo, llm)
        _add_action(repo, action="skip")

        result = service.run(hunt_id="estate-sale", dry_run=True)

        assert result.proposal_saved is False
        assert result.proposed_yaml  # the proposal is shown, not stored
        assert repo.list_pending_changes() == []
        # the actions are not marked: a dry run reads nothing away
        assert len(repo.list_user_actions(processed=False)) == 1


class TestTheFailures:
    def test_a_model_that_answers_nothing_is_an_error(self, repo: Repository) -> None:
        llm = FakeLLM("")
        service = RefinementService(repo, llm)
        _add_action(repo, action="skip")

        result = service.run(hunt_id="estate-sale")

        assert result.proposal_saved is False
        assert result.error is not None
        assert repo.list_pending_changes() == []
        # the actions are not marked: they are read again next time
        assert len(repo.list_user_actions(processed=False)) == 1

    def test_an_answer_that_is_not_a_plan_is_an_error(self, repo: Repository) -> None:
        llm = FakeLLM("I think the user wants more tools.")
        service = RefinementService(repo, llm)
        _add_action(repo, action="skip")

        result = service.run(hunt_id="estate-sale")

        assert result.proposal_saved is False
        assert result.error is not None
        assert repo.list_pending_changes() == []

    def test_a_plan_with_no_changes_writes_no_proposal(self, repo: Repository) -> None:
        llm = FakeLLM('{"changes": [], "summary": "no clear pattern"}')
        service = RefinementService(repo, llm)
        _add_action(repo, action="skip")

        result = service.run(hunt_id="estate-sale")

        assert result.proposal_saved is False
        assert repo.list_pending_changes() == []

    def test_a_model_that_raises_is_an_error(self, repo: Repository) -> None:
        class FailingLLM:
            def complete(self, system: str, prompt: str, **kwargs: Any) -> str:
                raise RuntimeError("the model is down")

        service = RefinementService(repo, FailingLLM())
        _add_action(repo, action="skip")

        result = service.run(hunt_id="estate-sale")

        assert result.proposal_saved is False
        assert result.error is not None
        assert "down" in str(result.error)


class TestParsingTheAnswer:
    def test_a_json_object_is_parsed(self) -> None:
        plan = parse_change_plan('{"changes": [], "summary": "x"}')
        assert plan is not None
        assert plan["changes"] == []

    def test_a_json_object_in_a_code_fence_is_parsed(self) -> None:
        plan = parse_change_plan('```json\n{"changes": [], "summary": "x"}\n```')
        assert plan is not None

    def test_a_json_object_with_text_around_it_is_parsed(self) -> None:
        plan = parse_change_plan('Here is the plan:\n{"changes": [], "summary": "x"}')
        assert plan is not None

    def test_a_trailing_comma_is_repaired(self) -> None:
        plan = parse_change_plan('{"changes": [], "summary": "x",}')
        assert plan is not None

    def test_text_that_is_not_json_is_not_a_plan(self) -> None:
        assert parse_change_plan("I think the user wants more tools.") is None

    def test_an_empty_answer_is_not_a_plan(self) -> None:
        assert parse_change_plan("") is None


class TestTheChangePlanItself:
    def test_a_rule_can_be_removed(self, repo: Repository) -> None:
        llm = FakeLLM(
            '{"changes": [{"action": "remove_include", "category": "tools"}], "summary": "x"}'
        )
        service = RefinementService(repo, llm)
        _add_action(repo, action="skip")

        service.run(hunt_id="estate-sale")

        rules = yaml.safe_load(repo.list_pending_changes()[0]["proposed_yaml"])
        categories = [entry["category"] for entry in rules["preferences"]["include"]]
        assert "tools" not in categories

    def test_a_rule_can_be_changed(self, repo: Repository) -> None:
        llm = FakeLLM(
            '{"changes": [{"action": "modify_include", "category": "tools",'
            ' "description": "cordless power tools"}], "summary": "x"}'
        )
        service = RefinementService(repo, llm)
        _add_action(repo, action="skip")

        service.run(hunt_id="estate-sale")

        rules = yaml.safe_load(repo.list_pending_changes()[0]["proposed_yaml"])
        entry = next(
            item for item in rules["preferences"]["include"] if item["category"] == "tools"
        )
        assert entry["description"] == "cordless power tools"

    def test_an_exclude_rule_can_be_added(self, repo: Repository) -> None:
        llm = FakeLLM(
            '{"changes": [{"action": "add_exclude", "category": "clothing",'
            ' "description": "used clothing"}], "summary": "x"}'
        )
        service = RefinementService(repo, llm)
        _add_action(repo, action="interest")

        service.run(hunt_id="estate-sale")

        rules = yaml.safe_load(repo.list_pending_changes()[0]["proposed_yaml"])
        categories = [entry["category"] for entry in rules["preferences"]["exclude"]]
        assert "clothing" in categories

    def test_a_rule_that_is_there_already_is_not_added_twice(self, repo: Repository) -> None:
        llm = FakeLLM(
            '{"changes": [{"action": "add_include", "category": "tools",'
            ' "description": "tools"}], "summary": "x"}'
        )
        service = RefinementService(repo, llm)
        _add_action(repo, action="skip")

        result = service.run(hunt_id="estate-sale")

        assert result.proposal_saved is False

    def test_an_unknown_action_is_ignored(self, repo: Repository) -> None:
        llm = FakeLLM(
            '{"changes": [{"action": "delete_everything", "category": "tools"}], "summary": "x"}'
        )
        service = RefinementService(repo, llm)
        _add_action(repo, action="skip")

        result = service.run(hunt_id="estate-sale")

        assert result.proposal_saved is False
