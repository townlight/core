"""Townlight Core LLM abstraction.

Public API entry point for downstream apps (records-ai, townlight_meetings). Exposes:

- Provider abstraction (LLMProvider ABC, registry, built-in Ollama/OpenAI/Anthropic).
- Prompt template ORM, rendering, and 3-step override resolution (DB override → code-level override → townlight_core default).
- Model registry ORM, Pydantic schemas, async service, and FastAPI admin router.
- Token-budgeted context assembly and prompt-injection defense.
- Structured-output helper (Pydantic-validated, retry-on-malformed).

Importing this package triggers registration of the three built-in providers
(Ollama, OpenAI, Anthropic) via decorator side effects.

Per ADR-0004: NO cost tracking, NO budget enforcement, NO live LLM calls
performed at import time.
"""
from __future__ import annotations

# Context utilities (Step 3d)
from townlight_core.llm.context import (
    DEFAULT_CONTEXT_WINDOW,
    ContextBlock,
    TokenBudget,
    assemble_context,
    blocks_to_prompt,
    count_tokens,
    estimate_tokens,
    sanitize_for_llm,
)

# Provider factory (Step 3 audit fix — PROVIDER-CONFIG-001)
from townlight_core.llm.factory import CONFIG_SCHEMAS, build_provider

# Providers (Step 3b)
from townlight_core.llm.providers import (
    PROVIDER_REGISTRY,
    AnthropicConfig,
    AnthropicProvider,
    LLMProvider,
    OllamaConfig,
    OllamaProvider,
    OpenAIConfig,
    OpenAIProvider,
    get_provider,
    list_providers,
    register_provider,
)

# Registry (Step 3a + 3d)
from townlight_core.llm.registry import (
    MissingModelError,
    ModelRegistry,
    ModelRegistryCreate,
    ModelRegistryRead,
    ModelRegistryServiceError,
    ModelRegistryUpdate,
    get_active_model,
    get_active_model_context_window,
    model_registry_router,
    require_active_model,
)

# Structured output (Step 3d)
from townlight_core.llm.structured import (
    DEFAULT_MAX_ATTEMPTS,
    StructuredOutput,
    StructuredOutputFailure,
)

# Templates (Step 3a + 3c)
from townlight_core.llm.templates import (
    OVERRIDE_REGISTRY,
    TOWNLIGHT_CORE_DEFAULT_APP,
    PromptTemplate,
    PromptTemplateCreate,
    PromptTemplateError,
    PromptTemplateNotFoundError,
    PromptTemplateRead,
    PromptTemplateRenderError,
    RenderedPrompt,
    register_template_override,
    render_template,
    resolve_template,
    unregister_template_override,
)

__all__ = [
    "CONFIG_SCHEMAS",
    "DEFAULT_CONTEXT_WINDOW",
    "DEFAULT_MAX_ATTEMPTS",
    "OVERRIDE_REGISTRY",
    "PROVIDER_REGISTRY",
    "TOWNLIGHT_CORE_DEFAULT_APP",
    "AnthropicConfig",
    "AnthropicProvider",
    "ContextBlock",
    # Providers
    "LLMProvider",
    "MissingModelError",
    # Registry
    "ModelRegistry",
    "ModelRegistryCreate",
    "ModelRegistryRead",
    "ModelRegistryServiceError",
    "ModelRegistryUpdate",
    "OllamaConfig",
    "OllamaProvider",
    "OpenAIConfig",
    "OpenAIProvider",
    # Templates
    "PromptTemplate",
    "PromptTemplateCreate",
    "PromptTemplateError",
    "PromptTemplateNotFoundError",
    "PromptTemplateRead",
    "PromptTemplateRenderError",
    "RenderedPrompt",
    # Structured output
    "StructuredOutput",
    "StructuredOutputFailure",
    # Context utilities
    "TokenBudget",
    "assemble_context",
    "blocks_to_prompt",
    # Provider factory
    "build_provider",
    "count_tokens",
    "estimate_tokens",
    "get_active_model",
    "get_active_model_context_window",
    "get_provider",
    "list_providers",
    "model_registry_router",
    "register_provider",
    "register_template_override",
    "render_template",
    "require_active_model",
    "resolve_template",
    "sanitize_for_llm",
    "unregister_template_override",
]
