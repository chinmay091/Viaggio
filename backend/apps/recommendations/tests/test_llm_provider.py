"""
Tests for the LLMProvider interface + registry (P4-F3, P4-D3).

No DB access: the rule-based provider is a pure identity passthrough, so the
fixtures use unsaved ``Place`` instances.
"""

from decimal import Decimal

import pytest
from django.core.exceptions import ImproperlyConfigured

from apps.places.models import Place
from apps.recommendations.llm import (
    LLMProvider,
    RuleBasedProvider,
    get_llm_provider,
)
from apps.recommendations.scoring import ScoredPlace


def _scored() -> list[ScoredPlace]:
    a = Place(name="Cafe A", rating=Decimal("4.5"))
    b = Place(name="Bistro B", rating=Decimal("3.0"))
    return [
        ScoredPlace(place=a, distance_m=120.0, score=Decimal("80.50"), reasons=["rating 4.5/5"]),
        ScoredPlace(place=b, distance_m=300.0, score=Decimal("41.00"), reasons=[]),
    ]


def test_default_resolves_to_rule_based_via_settings(settings):
    """No name given -> settings.VIAGGIO_LLM_PROVIDER (default rule_based)."""
    provider = get_llm_provider()
    assert isinstance(provider, RuleBasedProvider)
    assert isinstance(provider, LLMProvider)
    assert provider.name == "rule_based"


def test_rule_based_passthrough_preserves_order_scores():
    scored = _scored()
    result = get_llm_provider("rule_based").rank_and_explain(job=None, candidates=[], scored=scored)
    assert [sp.place for sp in result] == [sp.place for sp in scored]
    assert [sp.score for sp in result] == [sp.score for sp in scored]
    assert [sp.distance_m for sp in result] == [sp.distance_m for sp in scored]
    assert [sp.reasons for sp in result] == [sp.reasons for sp in scored]
    assert result is not scored  # fresh list — no aliasing of the input


@pytest.mark.parametrize(
    ("name", "message"),
    [
        ("gemini", "provider 'gemini' is not implemented in P4; set VIAGGIO_LLM_PROVIDER=rule_based"),
        ("ollama", "provider 'ollama' is not implemented in P4; set VIAGGIO_LLM_PROVIDER=rule_based"),
    ],
)
def test_unimplemented_providers_raise_at_construction(name, message):
    with pytest.raises(NotImplementedError) as exc_info:
        get_llm_provider(name)
    assert str(exc_info.value) == message


def test_unknown_provider_name_raises_improperly_configured():
    with pytest.raises(ImproperlyConfigured) as exc_info:
        get_llm_provider("nope")
    message = str(exc_info.value)
    assert "nope" in message
    # The error carries the exact allowed keys (risk #5, fails fast).
    assert "rule_based" in message and "gemini" in message and "ollama" in message


def test_settings_override_via_settings_fixture(settings):
    """'gemini' is a valid key but unimplemented — proves the settings value
    is what drives resolution (the default rule_based would pass through)."""
    settings.VIAGGIO_LLM_PROVIDER = "gemini"
    with pytest.raises(NotImplementedError, match="provider 'gemini'"):
        get_llm_provider()
