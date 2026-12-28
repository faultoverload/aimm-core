"""The per-section ``api_key_var``: which environment variable holds the key.

A service reads its key from one environment variable, the one its provider names
(``api_key_env`` on the provider's config class). A section that talks to a server of
its own - OpenCode Go, a self-hosted model, a gateway - has a key of its own, in a
variable of its own. The section says which variable that is:

```toml
[ai.opencode]
provider = "openai"
base_url = "https://opencode.ai/zen/go/v1"
api_key_var = "OPENCODE_GO_API_KEY"
```

The key never goes into git: it is read from the environment when the section is loaded.
The section's own ``api_key`` still wins, and a provider's own variable is still read
when the section names none.

The name is ``api_key_var`` and not ``api_key_env`` on purpose: ``api_key_env`` is the
**provider's** own variable, a class attribute a provider (aimm-openai, a package of
its own) sets. A section may not take that name, or the section's own variable would
take the provider's place and the provider's variable would stop being read.
"""

from __future__ import annotations

import pytest

from aimm_core.ai import AIConfig
from aimm_core.testing import DemoAIConfig


class TestApiKeyVar:
    def test_the_key_is_read_from_the_variable_the_section_names(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("OPENCODE_GO_API_KEY", "key-from-opencode")
        config = AIConfig(name="opencode", api_key_var="OPENCODE_GO_API_KEY")
        assert config.api_key == "key-from-opencode"

    def test_the_key_is_stripped(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("OPENCODE_GO_API_KEY", "  key-from-opencode  ")
        config = AIConfig(name="opencode", api_key_var="OPENCODE_GO_API_KEY")
        assert config.api_key == "key-from-opencode"

    def test_a_section_without_a_key_has_none(self) -> None:
        assert AIConfig(name="opencode").api_key is None

    def test_the_section_own_key_wins(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("OPENCODE_GO_API_KEY", "key-from-opencode")
        config = AIConfig(name="opencode", api_key_var="OPENCODE_GO_API_KEY", api_key="own")
        assert config.api_key == "own"

    def test_a_variable_that_is_not_set_leaves_the_key_unset(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("OPENCODE_GO_API_KEY", raising=False)
        config = AIConfig(name="opencode", api_key_var="OPENCODE_GO_API_KEY")
        assert config.api_key is None

    def test_a_variable_that_is_empty_leaves_the_key_unset(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("OPENCODE_GO_API_KEY", "")
        config = AIConfig(name="opencode", api_key_var="OPENCODE_GO_API_KEY")
        assert config.api_key is None

    def test_the_provider_own_variable_is_read_when_the_section_names_none(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # the provider's own variable still works: the section only overrides it
        monkeypatch.setenv("DEMO_AI_KEY", "key-from-demo")
        assert DemoAIConfig(name="demo").api_key == "key-from-demo"

    def test_the_provider_own_variable_is_read_when_the_section_names_another(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # the section names one variable; the provider's own is not read then
        monkeypatch.setenv("DEMO_AI_KEY", "key-from-demo")
        monkeypatch.setenv("OPENCODE_GO_API_KEY", "key-from-opencode")
        config = DemoAIConfig(name="demo", api_key_var="OPENCODE_GO_API_KEY")
        assert config.api_key == "key-from-opencode"

    def test_a_variable_that_is_not_a_string_is_refused(self) -> None:
        with pytest.raises(ValueError, match="api_key_var"):
            AIConfig(name="opencode", api_key_var=123)  # type: ignore[arg-type]

    def test_a_variable_that_is_empty_is_refused(self) -> None:
        with pytest.raises(ValueError, match="api_key_var"):
            AIConfig(name="opencode", api_key_var="")

    def test_the_variable_the_section_names_is_in_the_error(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # a service that needs a key says which variable to set
        monkeypatch.setattr(DemoAIConfig, "requires_api_key", True)
        monkeypatch.delenv("DEMO_AI_KEY", raising=False)
        with pytest.raises(ValueError, match="DEMO_AI_KEY"):
            DemoAIConfig(name="demo")

    def test_the_variable_the_section_names_is_in_the_error_too(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(DemoAIConfig, "requires_api_key", True)
        monkeypatch.delenv("OPENCODE_GO_API_KEY", raising=False)
        with pytest.raises(ValueError, match="OPENCODE_GO_API_KEY"):
            DemoAIConfig(name="demo", api_key_var="OPENCODE_GO_API_KEY")


class TestApiKeyVarIsAnOption:
    def test_the_variable_is_a_settable_option(self) -> None:
        # a section's options are its fields; a class attribute is not one
        from aimm_core.marketplaces.base import option_names

        assert "api_key_var" in option_names(AIConfig)

    def test_the_provider_variable_is_not_a_settable_option(self) -> None:
        # the provider's own variable is a class attribute: a section may not set it
        from aimm_core.marketplaces.base import option_names

        assert "api_key_env" not in option_names(AIConfig)
