"""Base entity and shared helpers for the Anova Precision Oven integration."""
from __future__ import annotations

from collections.abc import Callable
from typing import Any

from homeassistant.core import callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import Entity
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, OVEN_MODEL_NAMES
from .coordinator import AnovaOvenConfigEntry, AnovaOvenCoordinator


def get_nested(
    data: dict[str, Any] | None, *keys: str, default: Any = None
) -> Any:
    """Safely traverse nested dicts, returning default if any step is missing or null."""
    current: Any = data
    for key in keys:
        if not isinstance(current, dict):
            return default
        current = current.get(key)
        if current is None:
            return default
    return current


@callback
def async_setup_device_entities(
    entry: AnovaOvenConfigEntry,
    async_add_entities: AddEntitiesCallback,
    create_entities: Callable[[AnovaOvenCoordinator, str], list[Entity]],
) -> None:
    """Register entities for existing and newly discovered oven devices."""
    coordinator = entry.runtime_data.coordinator
    known_devices: set[str] = set()

    @callback
    def handle_coordinator_update() -> None:
        new_entities: list[Entity] = []
        for device_id in coordinator.devices:
            if device_id in known_devices:
                continue
            known_devices.add(device_id)
            new_entities.extend(create_entities(coordinator, device_id))
        if new_entities:
            async_add_entities(new_entities)

    handle_coordinator_update()
    entry.async_on_unload(coordinator.async_add_listener(handle_coordinator_update))


class AnovaOvenEntity(CoordinatorEntity[AnovaOvenCoordinator]):
    """Base class for all Anova Oven entities."""

    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: AnovaOvenCoordinator,
        device_id: str,
    ) -> None:
        """Initialize the entity."""
        super().__init__(coordinator)
        self._device_id = device_id

    @property
    def device_info(self) -> DeviceInfo:
        """Return device metadata from coordinator state and info."""
        info = self.coordinator.get_device_info(self._device_id)
        state = self.coordinator.get_device_state(self._device_id)
        device_name = (
            info.get("name", "Anova Oven")
            if isinstance(info, dict)
            else "Anova Oven"
        )
        device_type = info.get("type") if isinstance(info, dict) else None
        model = OVEN_MODEL_NAMES.get(
            device_type, device_type or "Precision Oven"
        )

        kwargs: dict[str, Any] = {
            "identifiers": {(DOMAIN, self._device_id)},
            "name": device_name,
            "manufacturer": "Anova",
            "model": model,
            "sw_version": get_nested(state, "systemInfo", "firmwareVersion"),
            "hw_version": get_nested(state, "systemInfo", "hardwareVersion"),
        }
        if device_type:
            kwargs["model_id"] = device_type
        return DeviceInfo(**kwargs)

    @property
    def available(self) -> bool:
        """Return if entity is available."""
        if not self.coordinator.connected or not self.coordinator.last_update_success:
            return False
        if self._device_id not in self.coordinator.devices:
            return False
        device = self.coordinator.devices.get(self._device_id, {})
        return bool(device.get("state", {}))
