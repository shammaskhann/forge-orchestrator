"""The connectors FORGE has, by the name a definition gives in `adapter`."""

from ..contract import IntegrationDefinition, IntegrationErrorCode, IntegrationFailure, SecretStore
from .base import Connector, operation
from .github import GitHubConnector

KNOWN: dict[str, type[Connector]] = {"github": GitHubConnector}


def create(definition: IntegrationDefinition, store: SecretStore) -> Connector:
    kind = KNOWN.get(definition.adapter)
    if kind is None:
        raise IntegrationFailure(
            IntegrationErrorCode.INVALID_INPUT, f"{definition.id}: there is no connector with that name"
        )
    return kind(definition, store)


__all__ = ["KNOWN", "Connector", "GitHubConnector", "create", "operation"]
