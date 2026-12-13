"""Static always-on power provider for bare-metal hosts and local testing."""

from typing import TYPE_CHECKING, Any

from .base import PowerInfo, ProviderSpec

if TYPE_CHECKING:
    from headroom.config import NodeConfig


class StaticPowerProvider:
    """No-op provider representing an always-running VM or host."""

    def validate(self, node_id: str, raw: dict[str, Any]) -> ProviderSpec:
        machine_type = raw.get("machine_type", "static")
        if not isinstance(machine_type, str) or not machine_type.strip():
            raise ValueError(f"Node '{node_id}' static provider requires a non-empty machine_type")
        clean_type = machine_type.strip()
        return ProviderSpec(
            type="static",
            settings={"machine_type": clean_type},
            identity=("static", node_id),
        )

    def describe(self, node: "NodeConfig") -> PowerInfo:
        return PowerInfo(state="RUNNING", machine_type=str(node.provider.settings.get("machine_type", "static")))

    def start(self, node: "NodeConfig") -> None:
        return None

    def stop(self, node: "NodeConfig") -> None:
        return None
