"""The model providers FORGE has, by the name a definition gives in `adapter`."""

from ..contract import IntegrationDefinition, IntegrationErrorCode, IntegrationFailure, SecretStore
from .anthropic import AnthropicProvider
from .base import ModelProvider
from .openai_compatible import OpenAICompatibleProvider

KNOWN: dict[str, type[ModelProvider]] = {
    "openai_compatible": OpenAICompatibleProvider,
    "anthropic": AnthropicProvider,
}


def create(definition: IntegrationDefinition, store: SecretStore) -> ModelProvider:
    kind = KNOWN.get(definition.adapter)
    if kind is None:
        raise IntegrationFailure(
            IntegrationErrorCode.INVALID_INPUT, f"{definition.id}: there is no model provider with that name"
        )
    return kind(definition, store)


__all__ = ["KNOWN", "AnthropicProvider", "ModelProvider", "OpenAICompatibleProvider", "create"]
