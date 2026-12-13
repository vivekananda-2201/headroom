"""Pluggable VM power provider protocol and types."""

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, Protocol

if TYPE_CHECKING:
    from headroom.config import NodeConfig

PowerState = Literal["RUNNING", "TERMINATED", "STARTING", "STOPPING", "UNKNOWN"]


@dataclass(frozen=True)
class PowerInfo:
    """Normalized VM power state and hardware descriptor."""

    state: PowerState
    machine_type: str


@dataclass(frozen=True)
class ProviderSpec:
    """Validated provider declaration parsed from node configuration."""

    type: str
    settings: dict[str, Any]
    identity: tuple[Any, ...]


class PowerProvider(Protocol):
    """Protocol implemented by infrastructure power backends."""

    def validate(self, node_id: str, raw: dict[str, Any]) -> ProviderSpec:
        """Validate provider configuration and return a unique ProviderSpec."""
        ...

    def describe(self, node: "NodeConfig") -> PowerInfo:
        """Return current VM power state and machine descriptor."""
        ...

    def start(self, node: "NodeConfig") -> None:
        """Request asynchronous VM start."""
        ...

    def stop(self, node: "NodeConfig") -> None:
        """Request asynchronous VM stop."""
        ...
