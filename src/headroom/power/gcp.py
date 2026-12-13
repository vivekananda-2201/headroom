"""Google Compute Engine power provider."""

from typing import TYPE_CHECKING, Any

from .base import PowerInfo, PowerState, ProviderSpec

if TYPE_CHECKING:
    from headroom.config import NodeConfig

_STATUS_MAP: dict[str, PowerState] = {
    "PROVISIONING": "STARTING",
    "STAGING": "STARTING",
    "RUNNING": "RUNNING",
    "STOPPING": "STOPPING",
    "SUSPENDING": "STOPPING",
    "TERMINATED": "TERMINATED",
    "STOPPED": "TERMINATED",
    "SUSPENDED": "TERMINATED",
}


class GcpPowerProvider:
    """Power provider backed by Google Cloud Compute Engine InstancesClient."""

    def __init__(self, client: Any = None) -> None:
        self._client = client

    def _get_client(self) -> Any:
        if self._client is None:
            try:
                from google.cloud import compute_v1
            except ImportError as exc:
                raise RuntimeError(
                    "google-cloud-compute is required for provider.type='gcp'; install headroom[gcp]"
                ) from exc
            self._client = compute_v1.InstancesClient()
        return self._client

    def validate(self, node_id: str, raw: dict[str, Any]) -> ProviderSpec:
        settings: dict[str, str] = {}
        for key in ("project", "zone", "instance"):
            value = raw.get(key)
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"Node '{node_id}' gcp provider requires non-empty '{key}'")
            settings[key] = value.strip()
        identity = ("gcp", settings["project"], settings["zone"], settings["instance"])
        return ProviderSpec(type="gcp", settings=settings, identity=identity)

    @staticmethod
    def _dest(node: "NodeConfig") -> dict[str, str]:
        return {
            "project": str(node.provider.settings["project"]),
            "zone": str(node.provider.settings["zone"]),
            "instance": str(node.provider.settings["instance"]),
        }

    def describe(self, node: "NodeConfig") -> PowerInfo:
        vm = self._get_client().get(**self._dest(node), timeout=8)
        raw_status = str(getattr(vm, "status", "UNKNOWN")).upper()
        state: PowerState = _STATUS_MAP.get(raw_status, "UNKNOWN")
        machine_type = str(getattr(vm, "machine_type", "unknown")).rsplit("/", 1)[-1]
        vm_id = str(getattr(vm, "id", ""))
        descriptor = f"{vm_id}:{machine_type}" if vm_id else machine_type
        return PowerInfo(state=state, machine_type=descriptor)

    def start(self, node: "NodeConfig") -> None:
        self._get_client().start(**self._dest(node), timeout=12, retry=None)

    def stop(self, node: "NodeConfig") -> None:
        self._get_client().stop(**self._dest(node), timeout=12, retry=None)
