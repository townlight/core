"""Townlight Core LLM provider abstraction and built-in implementations.

Importing this package triggers registration of three built-in providers:
ollama, openai, anthropic. Consumers may register additional providers via
`@register_provider` without modifying townlight_core source.
"""
from __future__ import annotations

from townlight_core.llm.providers.anthropic import AnthropicProvider
from townlight_core.llm.providers.base import LLMProvider
from townlight_core.llm.providers.config import (
    AnthropicConfig,
    OllamaConfig,
    OpenAIConfig,
)

# Trigger decorator-based registration of built-in providers.
# Concrete classes are also re-exported below for explicit imports.
from townlight_core.llm.providers.ollama import OllamaProvider
from townlight_core.llm.providers.openai import OpenAIProvider
from townlight_core.llm.providers.registry import (
    PROVIDER_REGISTRY,
    get_provider,
    list_providers,
    register_provider,
)

__all__ = [
    "PROVIDER_REGISTRY",
    "AnthropicConfig",
    "AnthropicProvider",
    "LLMProvider",
    "OllamaConfig",
    "OllamaProvider",
    "OpenAIConfig",
    "OpenAIProvider",
    "get_provider",
    "list_providers",
    "register_provider",
]
