"""Switch platform for Anova Precision Oven."""
from __future__ import annotations

from typing import Any

from homeassistant.components.switch import SwitchEntity
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import CMD_APO_SET_LAMP
from .coordinator import AnovaOvenConfigEntry, AnovaOvenCoordinator
from .entity import AnovaOvenEntity, async_setup_device_entities, get_nested


async def async_setup_entry(
    hass: HomeAssistant,
    entry: AnovaOvenConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Anova Oven switches based on a config entry."""
    async_setup_device_entities(
        entry,
        async_add_entities,
        lambda coordinator, device_id: [
            AnovaOvenLampSwitch(coordinator, device_id),
            AnovaOvenStopWhenDoneSwitch(coordinator, device_id),
        ],
    )


class AnovaOvenLampSwitch(AnovaOvenEntity, SwitchEntity):
    """Oven lamp switch."""

    def __init__(
        self,
        coordinator: AnovaOvenCoordinator,
        device_id: str,
    ) -> None:
        """Initialize the lamp switch."""
        super().__init__(coordinator, device_id)
        self._attr_unique_id = f"{device_id}_lamp"
        self._attr_name = "Lamp"
        self._attr_icon = "mdi:lightbulb"

    @property
    def is_on(self) -> bool | None:
        """Return true if the lamp is on."""
        state = self.coordinator.get_device_state(self._device_id)
        if not state:
            return None

        return bool(get_nested(state, "nodes", "lamp", "on", default=False))

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Turn on the lamp."""
        await self.coordinator.send_command(
            self._device_id, CMD_APO_SET_LAMP, {"on": True}
        )

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Turn off the lamp."""
        await self.coordinator.send_command(
            self._device_id, CMD_APO_SET_LAMP, {"on": False}
        )


class AnovaOvenStopWhenDoneSwitch(AnovaOvenEntity, SwitchEntity):
    """Switch to stop the oven when the active cook timer finishes."""

    def __init__(
        self,
        coordinator: AnovaOvenCoordinator,
        device_id: str,
    ) -> None:
        """Initialize the stop-when-done switch."""
        super().__init__(coordinator, device_id)
        self._attr_unique_id = f"{device_id}_stop_when_done"
        self._attr_name = "Stop when timer finishes"
        self._attr_icon = "mdi:timer-off-outline"

    @property
    def is_on(self) -> bool:
        """Return true if the oven will stop when the timer ends."""
        return self._device_id in self.coordinator.stop_when_timer_done

    async def async_turn_on(self, **kwargs: Any) -> None:
        """Arm stopping the oven when the timer ends."""
        self.coordinator.stop_when_timer_done.add(self._device_id)
        self.coordinator.async_update_listeners()

    async def async_turn_off(self, **kwargs: Any) -> None:
        """Disarm stopping the oven when the timer ends."""
        self.coordinator.stop_when_timer_done.discard(self._device_id)
        self.coordinator.async_update_listeners()
