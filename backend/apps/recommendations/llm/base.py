"""
``LLMProvider`` interface + registry (P4-F3, P4-D3).

A provider refines/explains the deterministic F2 ranking — it never fetches.
The default contract of ``rank_and_explain`` is to return the rule-based
ranking as-is; LLM implementations refine/explain, they don't fetch.
``rule_based`` is the only provider that works in P4 (identity passthrough).
``gemini`` / ``ollama`` exist in the registry but raise
``NotImplementedError`` at construction — they can be implemented later
without API changes (v2 §5).

This module is deliberately dependency-free (no model imports, no settings
access at import time) so ``config.settings.base`` can import the registry
keys at settings load time for fail-fast validation (risk #5).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from typing import TYPE_CHECKING, Any

from django.core.exceptions import ImproperlyConfigured

if TYPE_CHECKING:  # pragma: no cover — annotation only
    from apps.recommendations.scoring import ScoredPlace

__all__ = [
    "LLMProvider",
    "RuleBasedProvider",
    "GeminiProvider",
    "OllamaProvider",
    "LLM_PROVIDER_KEYS",
    "get_llm_provider",
]


class LLMProvider(ABC):
    """A ranking/explanation provider for a recommendation job."""

    name: str

    @abstractmethod
    def rank_and_explain(
        self,
        job: Any,
        candidates: Any,
        scored: list[ScoredPlace],
    ) -> list[ScoredPlace]:
        """
        Refine/explain the deterministic F2 ranking and return the ranked
        list of ``ScoredPlace`` with per-item reason strings.
        """
        raise NotImplementedError


class RuleBasedProvider(LLMProvider):
    """Identity passthrough over the ``score_candidates`` output (P4-D3)."""

    name = "rule_based"

    def rank_and_explain(
        self,
        job: Any,
        candidates: Any,
        scored: list[ScoredPlace],
    ) -> list[ScoredPlace]:
        return list(scored)


class GeminiProvider(LLMProvider):
    """Registered but unimplemented in P4 (P4-D3)."""

    name = "gemini"

    def __init__(self) -> None:
        # The concrete rank_and_explain below is unreachable — construction
        # always raises first (abstract-method check runs before __init__).
        raise NotImplementedError(
            "provider 'gemini' is not implemented in P4; set VIAGGIO_LLM_PROVIDER=rule_based"
        )

    def rank_and_explain(
        self,
        job: Any,
        candidates: Any,
        scored: list[ScoredPlace],
    ) -> list[ScoredPlace]:
        raise NotImplementedError(
            "provider 'gemini' is not implemented in P4; set VIAGGIO_LLM_PROVIDER=rule_based"
        )


class OllamaProvider(LLMProvider):
    """Registered but unimplemented in P4 (P4-D3)."""

    name = "ollama"

    def __init__(self) -> None:
        # The concrete rank_and_explain below is unreachable — construction
        # always raises first (abstract-method check runs before __init__).
        raise NotImplementedError(
            "provider 'ollama' is not implemented in P4; set VIAGGIO_LLM_PROVIDER=rule_based"
        )

    def rank_and_explain(
        self,
        job: Any,
        candidates: Any,
        scored: list[ScoredPlace],
    ) -> list[ScoredPlace]:
        raise NotImplementedError(
            "provider 'ollama' is not implemented in P4; set VIAGGIO_LLM_PROVIDER=rule_based"
        )


_REGISTRY: dict[str, type[LLMProvider]] = {
    cls.name: cls for cls in (RuleBasedProvider, GeminiProvider, OllamaProvider)
}

#: Registry keys, sorted for a deterministic error message.
LLM_PROVIDER_KEYS: tuple[str, ...] = tuple(sorted(_REGISTRY))


def get_llm_provider(name: str | None = None) -> LLMProvider:
    """
    Resolve the provider for ``name``. ``None`` falls back to
    ``settings.VIAGGIO_LLM_PROVIDER`` (read lazily). Unknown keys raise
    ``ImproperlyConfigured`` carrying the exact allowed keys (risk #5).
    """
    if name is None:
        from django.conf import settings

        name = settings.VIAGGIO_LLM_PROVIDER
    provider_cls = _REGISTRY.get(name)
    if provider_cls is None:
        raise ImproperlyConfigured(
            f"Unknown LLM provider {name!r}; allowed keys: {list(LLM_PROVIDER_KEYS)}"
        )
    return provider_cls()
