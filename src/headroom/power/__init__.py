"""Power provider registry and multi-provider dispatcher."""

from typing import TYPE_CHECKING, Any

from .base import PowerInfo, PowerProvider, ProviderSpec
from .gcp import GcpPowerProvider
from .static import StaticPowerProvider

if TYPE_CHECKING:
    from headroom.config import NodeConfig

_REGISTRY: dict[str, type[Any]] = {
    "gcp": GcpPowerProvider,
    "static": StaticPowerProvider,
}


def validate_provider_spec(node_id: str, raw: Any) -> ProviderSpec:
    """Validate a node's provider dictionary against its declared provider type."""
    if not isinstance(raw, dict):
        raise ValueError(f"Node '{node_id}' must define a provider mapping")
    provider_type = raw.get("type")
    if not isinstance(provider_type, str) or provider_type not in _REGISTRY:
        supported = ", ".join(sorted(_REGISTRY))
        raise ValueError(f"Node '{node_id}' has unsupported provider type {provider_type!r}; choose from {supported}")
    provider = _REGISTRY[provider_type]()
    return provider.validate(node_id, raw)


class FleetPowerRouter:
    """Routes describe/start/stop calls to the matching backend provider for each node."""

    def __init__(self, overrides: dict[str, PowerProvider] | None = None) -> None:
        self._instances: dict[str, PowerProvider] = {
            name: cls() for name, cls in _REGISTRY.items()
        }
        if overrides:
            self._instances.update(overrides)

    def _for_node(self, node: "NodeConfig") -> PowerProvider:
        provider = self._instances.get(node.provider.type)
        if provider is None:
            raise ValueError(f"No power provider registered for type {node.provider.type!r}")
        return provider

    def describe(self, node: "NodeConfig") -> PowerInfo:
        return self._for_node(node).describe(node)

    def start(self, node: "NodeConfig") -> None:
        self._for_node(node).start(node)

    def stop(self, node: "NodeConfig") -> None:
        self._for_node(node).stop(node)


__all__ = [
    "FleetPowerRouter",
    "GcpPowerProvider",
    "PowerInfo",
    "PowerProvider",
    "ProviderSpec",
    "StaticPowerProvider",
    "validate_provider_spec",
]
