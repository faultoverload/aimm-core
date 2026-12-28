"""A section may say that its backend can answer a batch, whatever the backend says.

The estate-hunter hunt talks to OpenCode Go through the ordinary OpenAI-compatible
backend (``aimm-openai``, an upstream package this fork does not own). That backend
answers one listing at a time and says so: it does not set ``supports_batch``. The
fork cannot change an upstream package, and the hunt needs the rubric to be sent once
for a whole batch of listings, not once per listing.

So the section may answer for its backend: ``supports_batch = true`` in an ``[ai.*]``
section says that this service can take a batch, whatever the backend's own answer is.
Without the option, the backend's answer stands and nothing changes for anyone else.

This is a seam, not a duplication: the batch contract itself (the prompt, the verdicts,
the reading of the answer) is the core's, and the rule that makes a verdict (the rubric)
is the product's.
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar

import pytest

from aimm_core.ai import BATCH_SYSTEM, AIConfig, supported_ai_backends
from aimm_core.config import Config
from aimm_core.testing import DemoAI, DemoAIConfig
from tests.engine_util import base_config, detailed, make_engine, tenant_config

OPENCODE_CONFIG = """
[marketplace.demo]
search_city = "houston"

[item.bike]
search_phrases = "bike"

[ai.opencode]
provider = "openai"
base_url = "https://opencode.ai/zen/go/v1"
model = "deepseek-v4-pro"
api_key_var = "OPENCODE_GO_API_KEY"
batch_mode = "batched"
batch_size = 10
supports_batch = true
"""


@dataclass
class FakeOpenAIConfig(DemoAIConfig):
    """The config of the OpenAI-compatible backend, as ``aimm-openai`` has it."""

    api_key_env: ClassVar[str | None] = None


class FakeOpenAI(DemoAI):
    """The OpenAI-compatible backend of ``aimm-openai``, without the network.

    It does not set ``supports_batch``: the upstream package answers one listing at a
    time. The section may still say that it can take a batch.
    """

    display_name = "OpenAI-compatible"
    config_class = FakeOpenAIConfig
    default_model = "gpt-4o-mini"
    supports_batch = False


class NoBatchAI(DemoAI):
    """A backend of an upstream package: it answers one listing at a time."""

    supports_batch = False


@pytest.fixture
def openai_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    """The OpenAI-compatible backend is installed in every test of this file."""
    monkeypatch.setitem(supported_ai_backends, "openai", FakeOpenAI)


@pytest.fixture
def config_file(tmp_path: Path) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(OPENCODE_CONFIG, encoding="utf-8")
    return path


class TestTheSectionMayAnswerForItsBackend:
    def test_the_option_is_read(self, config_file: Path, openai_provider: None) -> None:
        cfg = Config([config_file])
        assert cfg.ai["opencode"].supports_batch is True

    def test_the_default_leaves_the_backend_to_answer(self) -> None:
        # a section that says nothing keeps the backend's own answer
        assert AIConfig(name="opencode").supports_batch is None

    def test_the_option_must_be_a_boolean(self) -> None:
        with pytest.raises(ValueError):
            AIConfig(name="opencode", supports_batch="yes")  # type: ignore[arg-type]


class TestTheBatchReallyHappens:
    """The whole point: with the section saying yes, the batch is asked for at once."""

    @pytest.fixture(autouse=True)
    def _no_batch_backend(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """The AI service of the test answers one listing at a time, as an upstream one."""
        monkeypatch.setitem(supported_ai_backends, "demo", NoBatchAI)

    def _engine(self, ai_config: dict[str, Any]) -> Any:
        from aimm_core.engine import MemorySource

        config = {**base_config(ai={"demo": ai_config}), **tenant_config()}
        engine = make_engine(MemorySource(config))
        engine.open()
        return engine

    def _listings(self, engine: Any) -> None:
        tenant = engine.tenants["default"]
        for index in (1, 2):
            listing = detailed(str(index), title=f"Bike {index}")
            engine.enqueue(
                "evaluate_batch",
                tenant,
                {"item": "bike", "marketplace": "demo", "listing": listing.__dict__},
            )

    def _answer(self) -> str:
        return json.dumps(
            [
                {"listing_id": i, "verdict": "INTEREST", "confidence": 0.9, "reasoning": "yes"}
                for i in ("1", "2")
            ]
        )

    def _run(self, ai_config: dict[str, Any]) -> Any:
        """Run the two listings through the engine; return the AI service that answered."""
        engine = self._engine(ai_config)
        instance = engine.pool.instances(NoBatchAI)[0]

        async def run() -> None:
            await engine.start()
            instance.batch_answer = self._answer()
            self._listings(engine)
            await engine.drain(timeout=5)
            await engine.stop()

        asyncio.run(run())
        return engine, instance

    def test_the_section_makes_the_batch_happen(self) -> None:
        # the backend says it cannot take a batch (it is an upstream package); the
        # section says it can
        _, instance = self._run({"batch_mode": "batched", "supports_batch": True})
        # one request for the whole batch, and no request for a single listing
        assert len(instance.batch_requests) == 1
        assert instance.batch_requests[0]["ids"] == ["1", "2"]
        # the one request the service was given is the batch itself
        assert [r["system"] for r in instance.requests] == [BATCH_SYSTEM]

    def test_without_the_section_the_backend_is_asked_in_its_own_way(self) -> None:
        # the section says nothing: the backend's own answer stands, and the listings
        # are rated one by one, as aimm always did
        _, instance = self._run({"batch_mode": "batched"})
        assert instance.batch_requests == []
        assert len(instance.requests) == 2

    def test_the_section_can_refuse_a_batch_for_a_backend_that_answers_one(self) -> None:
        # the backend can take a batch, but this section does not want it to
        _, instance = self._run({"batch_mode": "batched", "supports_batch": False})
        assert instance.batch_requests == []
        assert len(instance.requests) == 2
