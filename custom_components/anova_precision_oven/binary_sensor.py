"""Binary sensor platform for Anova Precision Oven."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
    BinarySensorEntityDescription,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .coordinator import AnovaOvenConfigEntry, AnovaOvenCoordinator
from .entity import AnovaOvenEntity, async_setup_device_entities, get_nested


@dataclass(frozen=True, kw_only=True)
class AnovaOvenBinarySensorDescription(BinarySensorEntityDescription):
    """Describes an Anova Oven binary sensor."""

    is_on_fn: Callable[[dict[str, Any]], bool | None]
    extra_attrs_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None


# Flags the oven reports for hardware faults, as (label, path).
FAULT_FLAGS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("triacs_failed", ("systemInfo", "triacsFailed")),
    ("top_dry_bulb_overheated", ("nodes", "temperatureBulbs", "dryTop", "overheated")),
    (
        "bottom_dry_bulb_overheated",
        ("nodes", "temperatureBulbs", "dryBottom", "overheated"),
    ),
    ("wet_bulb_dose_failed", ("nodes", "temperatureBulbs", "wet", "doseFailed")),
    ("evaporator_failed", ("nodes", "steamGenerators", "evaporator", "failed")),
    ("evaporator_overheated", ("nodes", "steamGenerators", "evaporator", "overheated")),
    ("boiler_failed", ("nodes", "steamGenerators", "boiler", "failed")),
    ("boiler_overheated", ("nodes", "steamGenerators", "boiler", "overheated")),
    ("top_element_failed", ("nodes", "heatingElements", "top", "failed")),
    ("bottom_element_failed", ("nodes", "heatingElements", "bottom", "failed")),
    ("rear_element_failed", ("nodes", "heatingElements", "rear", "failed")),
    ("fan_failed", ("nodes", "fan", "failed")),
    ("lamp_failed", ("nodes", "lamp", "failed")),
    ("ui_communication_failed", ("nodes", "userInterfaceCircuit", "communicationFailed")),
)


def _flag(state: dict[str, Any], path: tuple[str, ...]) -> bool:
    return get_nested(state, *path) is True


def _active_faults(state: dict[str, Any]) -> list[str]:
    return [label for label, path in FAULT_FLAGS if _flag(state, path)]


BINARY_SENSOR_DESCRIPTIONS: tuple[AnovaOvenBinarySensorDescription, ...] = (
    AnovaOvenBinarySensorDescription(
        key="descale_required",
        name="Descale required",
        device_class=BinarySensorDeviceClass.PROBLEM,
        icon="mdi:water-alert",
        is_on_fn=lambda s: _flag(
            s, ("nodes", "steamGenerators", "boiler", "descaleRequired")
        ),
    ),
    AnovaOvenBinarySensorDescription(
        key="fault",
        name="Fault",
        device_class=BinarySensorDeviceClass.PROBLEM,
        is_on_fn=lambda s: bool(_active_faults(s)),
        extra_attrs_fn=lambda s: {"faults": _active_faults(s)},
    ),
    AnovaOvenBinarySensorDescription(
        key="connectivity",
        name="Connectivity",
        device_class=BinarySensorDeviceClass.CONNECTIVITY,
        is_on_fn=lambda s: bool(get_nested(s, "systemInfo", "online", default=False)),
        extra_attrs_fn=lambda s: {
            "last_connected": get_nested(s, "systemInfo", "lastConnectedTimestamp"),
            "last_disconnected": get_nested(
                s, "systemInfo", "lastDisconnectedTimestamp"
            ),
            "firmware_version": get_nested(s, "systemInfo", "firmwareVersion"),
            "hardware_version": get_nested(s, "systemInfo", "hardwareVersion"),
        },
    ),
    AnovaOvenBinarySensorDescription(
        key="door",
        name="Door",
        device_class=BinarySensorDeviceClass.DOOR,
        is_on_fn=lambda s: not get_nested(s, "nodes", "door", "closed", default=True),
    ),
    AnovaOvenBinarySensorDescription(
        key="water_tank",
        name="Water tank",
        device_class=BinarySensorDeviceClass.PROBLEM,
        is_on_fn=lambda s: bool(
            get_nested(s, "nodes", "waterTank", "empty", default=False)
        ),
        extra_attrs_fn=lambda s: {
            "descale_required": _flag(
                s, ("nodes", "steamGenerators", "boiler", "descaleRequired")
            ),
        },
    ),
    AnovaOvenBinarySensorDescription(
        key="vent",
        name="Vent",
        device_class=BinarySensorDeviceClass.OPENING,
        is_on_fn=lambda s: bool(get_nested(s, "nodes", "vent", "open", default=False)),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: AnovaOvenConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Anova Oven binary sensors based on a config entry."""
    async_setup_device_entities(
        entry,
        async_add_entities,
        lambda coordinator, device_id: [
            AnovaOvenBinarySensor(coordinator, device_id, description)
            for description in BINARY_SENSOR_DESCRIPTIONS
        ],
    )


class AnovaOvenBinarySensor(AnovaOvenEntity, BinarySensorEntity):
    """Binary sensor entity for Anova Precision Oven."""

    entity_description: AnovaOvenBinarySensorDescription

    def __init__(
        self,
        coordinator: AnovaOvenCoordinator,
        device_id: str,
        description: AnovaOvenBinarySensorDescription,
    ) -> None:
        """Initialize the binary sensor."""
        super().__init__(coordinator, device_id)
        self.entity_description = description
        self._attr_unique_id = f"{device_id}_{description.key}"

    @property
    def is_on(self) -> bool | None:
        """Return the state of the binary sensor."""
        state = self.coordinator.get_device_state(self._device_id)
        if not state:
            return None
        return self.entity_description.is_on_fn(state)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return additional state attributes."""
        if self.entity_description.extra_attrs_fn is None:
            return {}
        state = self.coordinator.get_device_state(self._device_id)
        if not state:
            return {}
        return self.entity_description.extra_attrs_fn(state)
