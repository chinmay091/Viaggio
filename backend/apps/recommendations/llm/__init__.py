"""
LLM provider registry for the recommendation engine (P4-F3, P4-D3).

``rule_based`` is the only provider that works in P4 (identity passthrough of
the deterministic F2 scorer). ``gemini`` / ``ollama`` are registered but raise
``NotImplementedError`` at construction — they can be implemented later
without API changes (v2 §5).
"""

from .base import (
    LLMProvider,
    RuleBasedProvider,
    GeminiProvider,
    OllamaProvider,
    LLM_PROVIDER_KEYS,
    get_llm_provider,
)

__all__ = [
    "LLMProvider",
    "RuleBasedProvider",
    "GeminiProvider",
    "OllamaProvider",
    "LLM_PROVIDER_KEYS",
    "get_llm_provider",
]
