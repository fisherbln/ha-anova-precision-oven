"""Climate platform for Anova Precision Oven."""
from __future__ import annotations

import logging
from typing import Any, ClassVar

from homeassistant.components.climate import (
    ClimateEntity,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util.unit_conversion import TemperatureConverter

from .const import (
    ATTR_DURATION,
    ATTR_FAN_SPEED,
    ATTR_HEATING_ELEMENTS,
    ATTR_MODE,
    ATTR_PREHEAT,
    ATTR_PROBE_TEMPERATURE,
    ATTR_RACK_POSITION,
    ATTR_STAGES,
    ATTR_STEAM,
    ATTR_STOP_WHEN_DONE,
    ATTR_TITLE,
    ATTR_VENT_OPEN,
    ATTR_WAIT_FOR_START,
    CMD_APO_START,
    CMD_APO_STOP,
    COOK_MODE_DRY,
    DEFAULT_TEMPERATURE_CELSIUS,
    OVEN_TYPE_V1,
    OVEN_TYPE_V2,
    TEMP_MAX_CELSIUS,
    TEMP_MIN_CELSIUS,
)
from .cook import (
    CookValidationError,
    build_cook_stages,
    build_start_payload,
    prepare_custom_stages,
    retarget_stages,
)
from .coordinator import AnovaOvenConfigEntry, AnovaOvenCoordinator
from .entity import AnovaOvenEntity, async_setup_device_entities, get_nested

_LOGGER = logging.getLogger(__name__)

HVAC_MODE_MAPPING = {
    "idle": HVACMode.OFF,
    "cook": HVACMode.HEAT,
    "preheat": HVACMode.HEAT,
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: AnovaOvenConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up Anova Oven climate based on a config entry."""
    async_setup_device_entities(
        entry,
        async_add_entities,
        lambda coordinator, device_id: [AnovaOvenClimate(coordinator, device_id)],
    )


class AnovaOvenClimate(AnovaOvenEntity, ClimateEntity):
    """Anova Oven climate control."""

    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_supported_features = (
        ClimateEntityFeature.TARGET_TEMPERATURE
        | ClimateEntityFeature.TURN_ON
        | ClimateEntityFeature.TURN_OFF
    )
    _attr_hvac_modes: ClassVar[list[HVACMode]] = [HVACMode.OFF, HVACMode.HEAT]
    _attr_min_temp = TEMP_MIN_CELSIUS
    _attr_max_temp = TEMP_MAX_CELSIUS
    _attr_target_temperature_step = 5

    def __init__(
        self,
        coordinator: AnovaOvenCoordinator,
        device_id: str,
    ) -> None:
        """Initialize the climate entity."""
        super().__init__(coordinator, device_id)
        self._attr_unique_id = f"{device_id}_climate"
        # Target chosen while the oven is off; used when it's turned on
        self._pending_target: float | None = None
        self._attr_name = None

    @property
    def hvac_mode(self) -> HVACMode:
        """Return current HVAC mode."""
        state = self.coordinator.get_device_state(self._device_id)
        if not state:
            return HVACMode.OFF

        mode = get_nested(state, "state", "mode", default="idle")
        return HVAC_MODE_MAPPING.get(mode, HVACMode.OFF)

    @property
    def hvac_action(self) -> HVACAction:
        """Return current HVAC action."""
        state = self.coordinator.get_device_state(self._device_id)
        if not state:
            return HVACAction.OFF

        mode = get_nested(state, "state", "mode", default="idle")
        if mode == "preheat":
            return HVACAction.PREHEATING
        if mode == "cook":
            return HVACAction.HEATING
        return HVACAction.OFF

    @property
    def native_current_temperature(self) -> float | None:
        """Return the current temperature in Celsius."""
        state = self.coordinator.get_device_state(self._device_id)
        if not state:
            return None

        bulb = get_nested(state, "nodes", "temperatureBulbs", "mode", default="dry")
        return get_nested(state, "nodes", "temperatureBulbs", bulb, "current", "celsius")

    @property
    def native_target_temperature(self) -> float | None:
        """Return the target temperature in Celsius."""
        state = self.coordinator.get_device_state(self._device_id)
        if not state:
            return None

        if self.hvac_mode == HVACMode.OFF and self._pending_target is not None:
            return self._pending_target
        bulb = get_nested(state, "nodes", "temperatureBulbs", "mode", default="dry")
        return get_nested(state, "nodes", "temperatureBulbs", bulb, "setpoint", "celsius")

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Return additional state attributes."""
        state = self.coordinator.get_device_state(self._device_id)
        if not state:
            return {}

        temp_mode = get_nested(state, "nodes", "temperatureBulbs", "mode")
        attrs: dict[str, Any] = {
            "temperature_mode": temp_mode,
            "timer_mode": get_nested(state, "nodes", "timer", "mode"),
            "timer_current": get_nested(state, "nodes", "timer", "current"),
            "timer_initial": get_nested(state, "nodes", "timer", "initial"),
            "humidity": get_nested(
                state, "nodes", "steamGenerators", "relativeHumidity", "current"
            ),
            "stop_when_done": self._device_id in self.coordinator.stop_when_timer_done,
        }

        if temp_mode == "wet":
            attrs["wet_temperature_celsius"] = get_nested(
                state, "nodes", "temperatureBulbs", "wet", "current", "celsius"
            )

        return attrs

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        """Set new target HVAC mode."""
        if hvac_mode == HVACMode.OFF:
            await self._async_turn_off()
        elif hvac_mode == HVACMode.HEAT:
            await self._async_turn_on()

    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Set new target temperature."""
        temperature = kwargs.get(ATTR_TEMPERATURE)
        if temperature is None:
            return

        if not isinstance(temperature, (int, float)):
            raise ServiceValidationError(
                f"Invalid temperature type: {type(temperature).__name__}"
            )

        if temperature < TEMP_MIN_CELSIUS or temperature > TEMP_MAX_CELSIUS:
            raise ServiceValidationError(
                f"Temperature {temperature}°C out of range "
                f"({TEMP_MIN_CELSIUS}-{TEMP_MAX_CELSIUS}°C)"
            )

        if self.hvac_mode == HVACMode.HEAT:
            await self._async_adjust_running_cook(temperature)
        else:
            self._pending_target = temperature
            self.async_write_ha_state()

    async def async_turn_on(self) -> None:
        """Turn on the oven."""
        await self._async_turn_on()

    async def async_turn_off(self) -> None:
        """Turn off the oven."""
        await self._async_turn_off()

    async def _async_turn_on(self) -> None:
        """Start cooking with current or default temperature."""
        target_temp = self.native_target_temperature
        if target_temp is None:
            target_temp = DEFAULT_TEMPERATURE_CELSIUS

        await self._async_start_cook(target_temp)
        self._pending_target = None

    async def _async_turn_off(self) -> None:
        """Stop cooking."""
        await self.coordinator.send_command(self._device_id, CMD_APO_STOP)

    async def _async_start_cook(self, temperature: float) -> None:
        """Start cooking with specified temperature.

        Note: this always starts a fresh single-stage dry-mode cook with
        default fan speed and top+rear heating. It will overwrite any
        in-progress multi-stage or steam cook started from the Anova app.
        """
        stages = build_cook_stages(
            temperature_c=temperature,
            heating_elements=("top", "rear"),
            preheat=False,
            title="Cook",
        )
        await self._async_send_stages(stages)

    async def _async_adjust_running_cook(self, temperature: float) -> None:
        """Change the running cook's temperature, keeping its other settings."""
        state = self.coordinator.get_device_state(self._device_id) or {}
        cook = state.get("cook") if isinstance(state.get("cook"), dict) else {}
        stages = cook.get("stages") if isinstance(cook.get("stages"), list) else []
        timer = get_nested(state, "nodes", "timer")
        timer_dict = timer if isinstance(timer, dict) else {}
        remaining_s = (
            timer_dict.get("current")
            if timer_dict.get("mode") in ("running", "paused")
            else None
        )
        timer_finished = (
            timer_dict.get("mode") == "idle"
            and timer_dict.get("initial") == 0
            and timer_dict.get("current") == 0
        )
        try:
            new_stages = retarget_stages(
                stages,
                cook.get("activeStageId"),
                temperature,
                remaining_s,
                timer_finished=timer_finished,
            )
        except CookValidationError as err:
            raise ServiceValidationError(str(err)) from err
        if new_stages is None:
            # Nothing to preserve (e.g. no stage info yet): simple cook
            await self._async_start_cook(temperature)
            return
        keep_stop = self._device_id in self.coordinator.stop_when_timer_done
        await self._async_send_stages(new_stages, keep_stop=keep_stop)

    # --- Entity services -------------------------------------------------

    def _device_type(self) -> str:
        device_info = self.coordinator.get_device_info(self._device_id)
        return device_info.get("type", OVEN_TYPE_V1) if device_info else OVEN_TYPE_V1

    def _to_celsius(self, value: float | None) -> float | None:
        """Convert a service temperature (in HA's unit system) to Celsius."""
        if value is None:
            return None
        return TemperatureConverter.convert(
            value, self.hass.config.units.temperature_unit, UnitOfTemperature.CELSIUS
        )

    async def _async_send_stages(
        self, stages: list[dict[str, Any]], *, keep_stop: bool = False
    ) -> None:
        payload = build_start_payload(stages, self._device_id, self._device_type())
        await self.coordinator.send_command(self._device_id, CMD_APO_START, payload)
        if not keep_stop:
            # A new cook replaces any stop-after-timer request from the last one
            self.coordinator.stop_when_timer_done.discard(self._device_id)
            self.coordinator.async_update_listeners()

    async def async_start_cook(self, **kwargs: Any) -> None:
        """Start a cook with full control over the oven's settings."""
        if self._device_type() == OVEN_TYPE_V2:
            raise ServiceValidationError(
                "start_cook builds v1 stages; on an Anova Precision Oven v2 use "
                "start_custom_cook with v2 stages"
            )
        duration = kwargs.get(ATTR_DURATION)
        try:
            stages = build_cook_stages(
                temperature_c=self._to_celsius(kwargs[ATTR_TEMPERATURE]),
                mode=kwargs.get(ATTR_MODE, COOK_MODE_DRY),
                heating_elements=kwargs.get(ATTR_HEATING_ELEMENTS, ["rear"]),
                fan_speed=kwargs.get(ATTR_FAN_SPEED, 100),
                steam=kwargs.get(ATTR_STEAM),
                vent_open=kwargs.get(ATTR_VENT_OPEN, False),
                rack_position=int(kwargs.get(ATTR_RACK_POSITION, 3)),
                probe_temperature_c=self._to_celsius(
                    kwargs.get(ATTR_PROBE_TEMPERATURE)
                ),
                duration_s=int(duration.total_seconds()) if duration else None,
                preheat=kwargs.get(ATTR_PREHEAT, True),
                wait_for_start=kwargs.get(ATTR_WAIT_FOR_START, False),
                title=kwargs.get(ATTR_TITLE, ""),
            )
        except CookValidationError as err:
            raise ServiceValidationError(str(err)) from err
        await self._async_send_stages(stages)
        if duration and kwargs.get(ATTR_STOP_WHEN_DONE, False):
            self.coordinator.stop_when_timer_done.add(self._device_id)
            self.coordinator.async_update_listeners()

    async def async_start_custom_cook(self, **kwargs: Any) -> None:
        """Start a cook from raw stages (e.g. copied from the cook session sensor)."""
        try:
            stages = prepare_custom_stages(kwargs[ATTR_STAGES])
        except CookValidationError as err:
            raise ServiceValidationError(str(err)) from err
        await self._async_send_stages(stages)
