"""The OpenCode Go section: the AI service of the estate-hunter hunt.

OpenCode Go is an OpenAI-compatible endpoint: ``https://opencode.ai/zen/go/v1``,
model ``deepseek-v4-pro``. It is reached through the ordinary OpenAI-compatible
backend (``provider = "openai"``); the section only says where the endpoint is and
which model to ask for.

The key is never in the config file and never in git: the section names the
environment variable it is read from (``api_key_var``), and the engine reads it
when the config is loaded.

    [ai.opencode]
    provider = "openai"
    base_url = "https://opencode.ai/zen/go/v1"
    model = "deepseek-v4-pro"
    api_key_var = "OPENCODE_GO_API_KEY"
    batch_mode = "batched"
    batch_size = 10

The ``openai`` backend itself lives in the ``aimm-openai`` package, which is not
installed here; a fake one with the same contract stands in for it, so that these
tests read a config file and never the network.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import ClassVar

import pytest

from aimm_core.ai import DEFAULT_BATCH_SIZE, AIConfig, supported_ai_backends
from aimm_core.config import Config
from aimm_core.testing import DemoAI, DemoAIConfig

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
    """The OpenAI-compatible backend of ``aimm-openai``, without the network."""

    display_name = "OpenAI-compatible"
    config_class = FakeOpenAIConfig
    default_model = "gpt-4o-mini"


@pytest.fixture
def openai_provider(monkeypatch: pytest.MonkeyPatch) -> None:
    """The OpenAI-compatible backend is installed in every test of this file."""
    monkeypatch.setitem(supported_ai_backends, "openai", FakeOpenAI)


@pytest.fixture
def config_file(tmp_path: Path) -> Path:
    path = tmp_path / "config.toml"
    path.write_text(OPENCODE_CONFIG, encoding="utf-8")
    return path


class TestOpenCodeGoSection:
    def test_the_section_is_read(self, config_file: Path, openai_provider: None) -> None:
        cfg = Config([config_file])
        section = cfg.ai["opencode"]
        assert section.provider == "openai"
        assert section.base_url == "https://opencode.ai/zen/go/v1"
        assert section.model == "deepseek-v4-pro"

    def test_the_key_comes_from_the_environment(
        self, config_file: Path, openai_provider: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # the key is read from the variable the section names, never from the file
        monkeypatch.setenv("OPENCODE_GO_API_KEY", "key-from-the-environment")
        cfg = Config([config_file])
        assert cfg.ai["opencode"].api_key == "key-from-the-environment"

    def test_the_key_is_not_in_the_config_file(
        self, config_file: Path, openai_provider: None, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # without the variable there is no key, and nothing to read from the file
        monkeypatch.delenv("OPENCODE_GO_API_KEY", raising=False)
        cfg = Config([config_file])
        assert cfg.ai["opencode"].api_key is None
        assert "key-from-the-environment" not in config_file.read_text(encoding="utf-8")

    def test_the_section_asks_for_batches(self, config_file: Path, openai_provider: None) -> None:
        cfg = Config([config_file])
        section = cfg.ai["opencode"]
        assert section.batch_mode == "batched"
        assert section.batch_size == 10

    def test_the_section_says_the_service_can_take_a_batch(
        self, config_file: Path, openai_provider: None
    ) -> None:
        # the OpenAI-compatible backend is an upstream package: it answers one listing at
        # a time, and the fork cannot change it. The section says it can take a batch.
        cfg = Config([config_file])
        assert cfg.ai["opencode"].supports_batch is True

    def test_the_default_batch_size_is_ten(self) -> None:
        assert DEFAULT_BATCH_SIZE == 10
        assert AIConfig(name="opencode").batch_size == 10

    def test_the_default_batch_mode_is_one_listing_at_a_time(self) -> None:
        # a config that says nothing keeps working as it always did
        assert AIConfig(name="opencode").batch_mode == "per_listing"

    def test_the_endpoint_is_the_one_of_the_legacy_app(self) -> None:
        # the legacy app (faultoverload/estate-hunter src/classifier.py) used this
        # endpoint and this model; the section must point at the same ones
        from aimm_core.batch import OPENCODE_GO_BASE_URL, OPENCODE_GO_MODEL

        assert OPENCODE_GO_BASE_URL == "https://opencode.ai/zen/go/v1"
        assert OPENCODE_GO_MODEL == "deepseek-v4-pro"
