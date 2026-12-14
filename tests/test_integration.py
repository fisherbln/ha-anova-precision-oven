"""End-to-end tests against Home Assistant with a fake oven websocket."""
from __future__ import annotations

import pytest
import voluptuous as vol
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM

from custom_components.anova_precision_oven.const import DOMAIN

from .conftest import DEVICE_ID, idle_state

CLIMATE = "climate.anova_precision_oven"


async def test_entities_from_real_state(hass, setup_oven):
    assert hass.states.get("binary_sensor.anova_precision_oven_descale_required").state == "on"
    fault = hass.states.get("binary_sensor.anova_precision_oven_fault")
    assert fault.state == "off" and fault.attributes["faults"] == []
    assert hass.states.get("sensor.anova_precision_oven_heating_power").state == "0"
    assert hass.states.get("sensor.anova_precision_oven_steam_mode").state == "idle"
    assert hass.states.get("sensor.anova_precision_oven_cook_session").state == "idle"
    assert hass.states.get("sensor.anova_precision_oven_cook_time").state == "0"
    assert hass.states.get("event.anova_precision_oven_cook") is not None
    # Per-element power sensors exist but are disabled by default
    assert hass.states.get("sensor.anova_precision_oven_top_element_power") is None
    # Inactive probe / wet setpoint sensors stay available (unknown, not unavailable)
    assert hass.states.get("sensor.anova_precision_oven_probe_temperature").state == "unknown"
    assert hass.states.get("sensor.anova_precision_oven_probe_temperature_setpoint").state == "unknown"
    assert hass.states.get("sensor.anova_precision_oven_wet_temperature_setpoint").state == "unknown"


async def test_start_cook_sends_v1_payload_in_fahrenheit(hass, setup_oven):
    hass.config.units = US_CUSTOMARY_SYSTEM
    _, _, ws, _ = setup_oven
    await hass.services.async_call(
        DOMAIN,
        "start_cook",
        {
            "entity_id": CLIMATE,
            "temperature": 350,
            "heating_elements": ["top", "rear"],
            "fan_speed": 60,
            "steam": 20,  # with steam the fan is locked at 100
            "rack_position": 2,
            "duration": {"minutes": 25},
        },
        blocking=True,
    )
    message = ws.sent[-1]
    assert message["command"] == "CMD_APO_START"
    assert message["payload"]["id"] == DEVICE_ID
    stages = message["payload"]["payload"]["stages"]
    assert [s["type"] for s in stages] == ["preheat", "cook"]
    cook = stages[1]
    assert cook["temperatureBulbs"]["dry"]["setpoint"]["fahrenheit"] == 350
    assert cook["temperatureBulbs"]["dry"]["setpoint"]["celsius"] == pytest.approx(176.67)
    assert cook["timer"] == {"initial": 1500}
    assert cook["rackPosition"] == 2
    assert cook["steamGenerators"]["steamPercentage"] == {"setpoint": 20}


async def test_probe_and_timer_are_exclusive(hass, setup_oven):
    with pytest.raises((vol.Invalid, ServiceValidationError)):
        await hass.services.async_call(
            DOMAIN,
            "start_cook",
            {"entity_id": CLIMATE, "temperature": 150, "probe_temperature": 60, "duration": 60},
            blocking=True,
        )


async def test_out_of_range_is_a_validation_error(hass, setup_oven):
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            DOMAIN,
            "start_cook",
            {"entity_id": CLIMATE, "temperature": 110, "mode": "sous_vide"},
            blocking=True,
        )


async def test_custom_cook_accepts_json_text(hass, setup_oven):
    _, _, ws, _ = setup_oven
    await hass.services.async_call(
        DOMAIN,
        "start_custom_cook",
        {"entity_id": CLIMATE, "stages": '[{"id": "a", "type": "cook", "stepType": "stage"}]'},
        blocking=True,
    )
    assert ws.sent[-1]["payload"]["payload"]["stages"][0]["id"] == "a"


async def test_rejected_command_raises(hass, setup_oven):
    _, _, ws, _ = setup_oven
    ws.reply = {"status": "error", "error": "Not allowed"}
    with pytest.raises(HomeAssistantError, match="Not allowed"):
        await hass.services.async_call(
            "climate", "turn_off", {"entity_id": CLIMATE}, blocking=True
        )


async def test_cook_events_fire_once(hass, setup_oven):
    _, _, _, push = setup_oven
    event_id = "event.anova_precision_oven_cook"

    cooking = idle_state()
    cooking["state"]["mode"] = "cook"
    cooking["cook"] = {
        "cookId": "c1",
        "activeStageId": "s1",
        "secondsElapsed": 120,
        "stages": [
            {"id": "s1", "type": "preheat", "rackPosition": 4},
            {"id": "s2", "type": "cook", "rackPosition": 4},
        ],
    }
    cooking["nodes"]["temperatureBulbs"]["dry"]["setpoint"] = {"celsius": 180, "fahrenheit": 356}
    cooking["nodes"]["temperatureBulbs"]["dry"]["current"]["celsius"] = 120
    cooking["nodes"]["heatingElements"]["rear"]["watts"] = 1800
    await push(cooking)
    assert hass.states.get(event_id).state == "unknown"
    assert hass.states.get("sensor.anova_precision_oven_heating_power").state == "1800"
    assert hass.states.get("sensor.anova_precision_oven_cook_session").state == "c1"
    assert hass.states.get("sensor.anova_precision_oven_active_stage").state == "1"
    assert hass.states.get("sensor.anova_precision_oven_rack_position").state == "4"
    assert hass.states.get("sensor.anova_precision_oven_cook_time").state == "120"

    # Within 1 °C of the setpoint but the oven is still in its preheat stage:
    # not preheated yet (the oven decides, by moving to the next stage).
    cooking["cook"]["activeStageId"] = "s1"
    cooking["nodes"]["temperatureBulbs"]["dry"]["current"]["celsius"] = 179.5
    cooking["nodes"]["timer"] = {"mode": "idle", "initial": 120, "current": 120}
    await push(cooking)
    assert hass.states.get(event_id).state == "unknown"

    cooking["cook"]["activeStageId"] = "s2"
    cooking["nodes"]["timer"] = {"mode": "running", "initial": 120, "current": 107}
    await push(cooking)
    first = hass.states.get(event_id)
    assert first.attributes["event_type"] == "preheated"

    # Same milestone again: no new event
    await push(cooking)
    assert hass.states.get(event_id).state == first.state

    cooking["nodes"]["temperatureProbe"] = {
        "connected": True,
        "current": {"celsius": 63.2},
        "setpoint": {"celsius": 63},
    }
    await push(cooking)
    assert hass.states.get(event_id).attributes["event_type"] == "probe_target_reached"

    # Real v1 behavior: at zero the timer resets to idle 0/0 and the oven keeps
    # holding temperature.
    cooking["nodes"]["timer"] = {"mode": "running", "initial": 120, "current": 3}
    await push(cooking)
    cooking["nodes"]["timer"] = {"mode": "idle", "initial": 0, "current": 0}
    await push(cooking)
    assert hass.states.get(event_id).attributes["event_type"] == "timer_finished"

    await push(idle_state())
    assert hass.states.get(event_id).attributes["event_type"] == "cook_ended"


async def test_action_definitions_match_schema_and_translations(hass, setup_oven):
    import json
    import pathlib

    from homeassistant.loader import async_get_integration
    from homeassistant.util.yaml import load_yaml_dict

    from custom_components.anova_precision_oven.services import (
        START_COOK_SCHEMA,
        START_CUSTOM_COOK_SCHEMA,
    )

    integration = await async_get_integration(hass, DOMAIN)
    root = pathlib.Path(integration.file_path)
    yaml_defs = await hass.async_add_executor_job(load_yaml_dict, str(root / "services.yaml"))
    translations = json.loads((root / "translations" / "en.json").read_text())["services"]
    schemas = {"start_cook": START_COOK_SCHEMA, "start_custom_cook": START_CUSTOM_COOK_SCHEMA}
    for name, schema in schemas.items():
        schema_fields = {str(key) for key in schema}
        assert set(yaml_defs[name]["fields"]) == schema_fields
        assert set(translations[name]["fields"]) == schema_fields
    assert hass.services.has_service(DOMAIN, "start_cook")
    assert hass.services.has_service(DOMAIN, "start_custom_cook")


async def test_lamp_and_stop_still_work(hass, setup_oven):
    _, _, ws, _ = setup_oven
    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": "switch.anova_precision_oven_lamp"}, blocking=True
    )
    assert ws.sent[-1]["command"] == "CMD_APO_SET_LAMP"
    await hass.services.async_call("climate", "turn_off", {"entity_id": CLIMATE}, blocking=True)
    assert ws.sent[-1]["command"] == "CMD_APO_STOP"


def _timer_state(timer_mode: str, current: int, initial: int = 120):
    state = idle_state()
    state["state"]["mode"] = "cook"
    state["cook"] = {"cookId": "c1", "activeStageId": "s2", "stages": [{"id": "s2", "type": "cook"}]}
    state["nodes"]["timer"] = {"mode": timer_mode, "initial": initial, "current": current}
    return state


@pytest.mark.parametrize(("stop_when_done", "expect_stop"), [(True, True), (False, False)])
async def test_stop_when_done(hass, setup_oven, stop_when_done, expect_stop):
    _, _, ws, push = setup_oven
    await hass.services.async_call(
        DOMAIN,
        "start_cook",
        {"entity_id": CLIMATE, "temperature": 150, "duration": 120, "stop_when_done": stop_when_done},
        blocking=True,
    )
    sent_before = len(ws.sent)
    await push(_timer_state("idle", 120))
    await push(_timer_state("running", 5))
    assert len(ws.sent) == sent_before
    await push(_timer_state("idle", 0, initial=0))
    await hass.async_block_till_done()
    stops = [m for m in ws.sent[sent_before:] if m["command"] == "CMD_APO_STOP"]
    assert bool(stops) is expect_stop


async def test_stop_when_done_is_off_by_default(hass, setup_oven):
    _, coordinator, _, _ = setup_oven
    await hass.services.async_call(
        DOMAIN, "start_cook", {"entity_id": CLIMATE, "temperature": 150, "duration": 60}, blocking=True
    )
    assert not coordinator.stop_when_timer_done


async def test_new_cook_cancels_pending_stop(hass, setup_oven):
    _, coordinator, _, _ = setup_oven
    await hass.services.async_call(
        DOMAIN,
        "start_cook",
        {"entity_id": CLIMATE, "temperature": 150, "duration": 60, "stop_when_done": True},
        blocking=True,
    )
    assert coordinator.stop_when_timer_done
    await hass.services.async_call(
        DOMAIN, "start_cook", {"entity_id": CLIMATE, "temperature": 150}, blocking=True
    )
    assert not coordinator.stop_when_timer_done


async def test_set_temperature_while_off_is_used_when_turned_on(hass, setup_oven):
    _, _, ws, _ = setup_oven
    sent = len(ws.sent)
    await hass.services.async_call(
        "climate", "set_temperature", {"entity_id": CLIMATE, "temperature": 200}, blocking=True
    )
    assert len(ws.sent) == sent  # nothing sent while off
    assert hass.states.get(CLIMATE).attributes["temperature"] == 200
    await hass.services.async_call("climate", "turn_on", {"entity_id": CLIMATE}, blocking=True)
    stage = ws.sent[-1]["payload"]["payload"]["stages"][0]
    assert stage["temperatureBulbs"]["dry"]["setpoint"]["celsius"] == 200


async def test_climate_converts_native_celsius_for_fahrenheit_users(hass, setup_oven):
    # The entity reports native Celsius; HA converts both ways for a °F install
    hass.config.units = US_CUSTOMARY_SYSTEM
    _, _, ws, _ = setup_oven
    await hass.services.async_call(
        "climate", "set_temperature", {"entity_id": CLIMATE, "temperature": 350}, blocking=True
    )
    attrs = hass.states.get(CLIMATE).attributes
    assert attrs["current_temperature"] == 72  # 22.29 °C, shown in whole °F
    assert attrs["temperature"] == 350
    assert attrs["min_temp"] == 77 and attrs["max_temp"] == 482
    await hass.services.async_call("climate", "turn_on", {"entity_id": CLIMATE}, blocking=True)
    setpoint = ws.sent[-1]["payload"]["payload"]["stages"][0]["temperatureBulbs"]["dry"]["setpoint"]
    assert setpoint["celsius"] == pytest.approx(176.67, abs=0.01)
    assert setpoint["fahrenheit"] == 350


async def test_set_temperature_while_cooking_keeps_the_cook(hass, setup_oven):
    from custom_components.anova_precision_oven.cook import build_cook_stages

    _, _, ws, push = setup_oven
    stages = build_cook_stages(
        temperature_c=150, heating_elements=["top", "bottom"], fan_speed=40, duration_s=600
    )
    state = idle_state()
    state["state"]["mode"] = "cook"
    state["cook"] = {"cookId": "c1", "activeStageId": stages[1]["id"], "stages": stages}
    state["nodes"]["timer"] = {"mode": "running", "initial": 600, "current": 321}
    await push(state)
    await hass.services.async_call(
        "climate", "set_temperature", {"entity_id": CLIMATE, "temperature": 175}, blocking=True
    )
    message = ws.sent[-1]
    assert message["command"] == "CMD_APO_START"
    sent_stages = message["payload"]["payload"]["stages"]
    assert [s["type"] for s in sent_stages] == ["cook"]
    cook = sent_stages[0]
    assert cook["temperatureBulbs"]["dry"]["setpoint"]["celsius"] == 175
    assert cook["heatingElements"]["bottom"] == {"on": True}
    assert cook["fan"] == {"speed": 40}
    assert cook["timer"] == {"initial": 321}


async def test_device_info_and_availability_on_disconnect(hass, setup_oven):
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers.update_coordinator import UpdateFailed

    entry, coordinator, _, _ = setup_oven
    dev_reg = dr.async_get(hass)
    device = dev_reg.async_get_device_by_identifier(
        (DOMAIN, DEVICE_ID), entry.entry_id
    )
    assert device is not None
    assert device.model == "Precision Oven"
    assert device.model_id == "oven_v1"
    assert device.sw_version == "2.1.16"
    assert device.hw_version == "120V1"

    coordinator.websocket = None
    coordinator.async_set_update_error(UpdateFailed("disconnected"))
    await hass.async_block_till_done()
    assert hass.states.get(CLIMATE).state == "unavailable"
    assert hass.states.get("sensor.anova_precision_oven_dry_temperature").state == "unavailable"


async def test_stop_when_done_switch_and_failed_command(hass, setup_oven):
    _, coordinator, ws, push = setup_oven
    switch_id = "switch.anova_precision_oven_stop_when_timer_finishes"
    assert hass.states.get(switch_id).state == "off"

    await hass.services.async_call(
        "switch", "turn_on", {"entity_id": switch_id}, blocking=True
    )
    assert hass.states.get(switch_id).state == "on"
    assert hass.states.get(CLIMATE).attributes["stop_when_done"] is True

    # Failed retarget should not disarm stop_when_timer_done
    state = _timer_state("running", 100)
    await push(state)
    ws.reply = {"status": "error", "error": "Busy"}
    with pytest.raises(HomeAssistantError):
        await hass.services.async_call(
            "climate", "set_temperature", {"entity_id": CLIMATE, "temperature": 180}, blocking=True
        )
    assert DEVICE_ID in coordinator.stop_when_timer_done

    await hass.services.async_call(
        "switch", "turn_off", {"entity_id": switch_id}, blocking=True
    )
    assert hass.states.get(switch_id).state == "off"


async def test_climate_out_of_range_raises_validation_error(hass, setup_oven):
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            "climate", "set_temperature", {"entity_id": CLIMATE, "temperature": 300}, blocking=True
        )


async def test_retarget_during_post_timer_hold_does_not_restart_timer(hass, setup_oven):
    from custom_components.anova_precision_oven.cook import build_cook_stages

    _, _, ws, push = setup_oven
    stages = build_cook_stages(temperature_c=150, preheat=False, duration_s=600)
    state = idle_state()
    state["state"]["mode"] = "cook"
    state["cook"] = {"cookId": "c1", "activeStageId": stages[0]["id"], "stages": stages}
    state["nodes"]["timer"] = {"mode": "idle", "initial": 0, "current": 0}
    await push(state)
    await hass.services.async_call(
        "climate", "set_temperature", {"entity_id": CLIMATE, "temperature": 175}, blocking=True
    )
    cook_stage = ws.sent[-1]["payload"]["payload"]["stages"][0]
    assert "timer" not in cook_stage
    assert "timerAdded" not in cook_stage


async def test_cook_events_on_replacement_cook_and_retarget(hass, setup_oven):
    _, coordinator, _, push = setup_oven
    event_id = "event.anova_precision_oven_cook"

    # First cook reaches preheated
    s1 = idle_state()
    s1["state"]["mode"] = "cook"
    s1["cook"] = {
        "cookId": "c1",
        "activeStageId": "st1",
        "stages": [{"id": "st1", "type": "cook"}],
    }
    s1["nodes"]["temperatureBulbs"]["dry"]["setpoint"]["celsius"] = 180
    s1["nodes"]["temperatureBulbs"]["dry"]["current"]["celsius"] = 180
    await push(s1)
    first = hass.states.get(event_id)
    assert first.attributes["event_type"] == "preheated"

    # Lowering temperature (new cookId, already at temp) must not re-fire preheated
    s2 = idle_state()
    s2["state"]["mode"] = "cook"
    s2["cook"] = {
        "cookId": "c2",
        "activeStageId": "st2",
        "stages": [{"id": "st2", "type": "cook"}],
    }
    s2["nodes"]["temperatureBulbs"]["dry"]["setpoint"]["celsius"] = 150
    s2["nodes"]["temperatureBulbs"]["dry"]["current"]["celsius"] = 180
    await push(s2)
    assert hass.states.get(event_id).state == first.state

    # Starting a new cook with preheat stage resets and fires preheated when done
    s3 = idle_state()
    s3["state"]["mode"] = "preheat"
    s3["cook"] = {
        "cookId": "c3",
        "activeStageId": "p3",
        "stages": [{"id": "p3", "type": "preheat"}, {"id": "c3_cook", "type": "cook"}],
    }
    s3["nodes"]["temperatureBulbs"]["dry"]["setpoint"]["celsius"] = 220
    s3["nodes"]["temperatureBulbs"]["dry"]["current"]["celsius"] = 180
    await push(s3)
    assert hass.states.get(event_id).state == first.state

    s3["state"]["mode"] = "cook"
    s3["cook"]["activeStageId"] = "c3_cook"
    s3["nodes"]["temperatureBulbs"]["dry"]["current"]["celsius"] = 220
    await push(s3)
    second = hass.states.get(event_id)
    assert second.state != first.state
    assert second.attributes["event_type"] == "preheated"

    # Switching cookId while a timer is running does not count as timer_finished
    s4 = _timer_state("running", 50)
    s4["cook"]["cookId"] = "c4"
    await push(s4)
    s5 = _timer_state("idle", 0, initial=0)
    s5["cook"]["cookId"] = "c5"
    await push(s5)
    assert coordinator.devices[DEVICE_ID].get("timer_finished_count", 0) == 0


async def test_null_nested_fields_do_not_crash(hass, setup_oven):
    _, _, _, push = setup_oven
    state = idle_state()
    state["systemInfo"] = None
    state["nodes"]["door"] = None
    state["nodes"]["waterTank"] = None
    state["nodes"]["vent"] = None
    state["nodes"]["lamp"] = None
    state["nodes"]["temperatureBulbs"] = None
    await push(state)
    assert hass.states.get("binary_sensor.anova_precision_oven_connectivity").state == "off"
    assert hass.states.get("binary_sensor.anova_precision_oven_door").state == "off"
    assert hass.states.get("switch.anova_precision_oven_lamp").state == "off"
    assert hass.states.get(CLIMATE).state == "off"


def _timed_cook_state(cook_id, timer_mode, current, initial=600):
    state = idle_state()
    state["state"]["mode"] = "cook"
    state["cook"] = {
        "cookId": cook_id,
        "activeStageId": "s2",
        "stages": [
            {
                "id": "s2",
                "type": "cook",
                "stepType": "stage",
                "temperatureBulbs": {
                    "mode": "dry",
                    "dry": {"setpoint": {"celsius": 150, "fahrenheit": 302}},
                },
                "heatingElements": {
                    "top": {"on": True},
                    "bottom": {"on": False},
                    "rear": {"on": False},
                },
                "fan": {"speed": 100},
                "timerAdded": True,
                "timer": {"initial": initial},
            }
        ],
    }
    state["nodes"]["timer"] = {"mode": timer_mode, "initial": initial, "current": current}
    return state


def _stops_since(ws, since):
    return [m for m in ws.sent[since:] if m["command"] == "CMD_APO_STOP"]


async def test_stop_when_done_survives_temperature_change(hass, setup_oven):
    """Changing the temperature re-sends the cook under a new cookId; keep the stop."""
    _, coordinator, ws, push = setup_oven
    await hass.services.async_call(
        DOMAIN,
        "start_cook",
        {"entity_id": CLIMATE, "temperature": 150, "duration": 600, "stop_when_done": True},
        blocking=True,
    )
    first_id = ws.sent[-1]["payload"]["payload"]["cookId"]
    await push(_timed_cook_state(first_id, "running", 500))
    await hass.services.async_call(
        "climate", "set_temperature", {"entity_id": CLIMATE, "temperature": 160}, blocking=True
    )
    new_id = ws.sent[-1]["payload"]["payload"]["cookId"]
    assert new_id != first_id
    await push(_timed_cook_state(new_id, "running", 495, initial=500))
    assert DEVICE_ID in coordinator.stop_when_timer_done

    since = len(ws.sent)
    await push(_timed_cook_state(new_id, "running", 3, initial=500))
    await push(_timed_cook_state(new_id, "idle", 0, initial=0))
    await hass.async_block_till_done()
    assert _stops_since(ws, since)


async def test_stop_when_done_survives_starting_over_a_running_cook(hass, setup_oven):
    """A stop_when_done cook started while another cook runs keeps its stop."""
    _, coordinator, ws, push = setup_oven
    await push(_timed_cook_state("from-the-app", "running", 900, initial=900))
    await hass.services.async_call(
        DOMAIN,
        "start_cook",
        {"entity_id": CLIMATE, "temperature": 150, "duration": 600, "stop_when_done": True},
        blocking=True,
    )
    new_id = ws.sent[-1]["payload"]["payload"]["cookId"]
    await push(_timed_cook_state(new_id, "running", 600))
    assert DEVICE_ID in coordinator.stop_when_timer_done


async def test_cook_started_elsewhere_drops_stop_when_done(hass, setup_oven):
    """A cook started outside HA (new, unknown cookId) must not be stopped by our timer."""
    _, coordinator, ws, push = setup_oven
    await hass.services.async_call(
        DOMAIN,
        "start_cook",
        {"entity_id": CLIMATE, "temperature": 150, "duration": 600, "stop_when_done": True},
        blocking=True,
    )
    ours = ws.sent[-1]["payload"]["payload"]["cookId"]
    await push(_timed_cook_state(ours, "running", 500))
    assert DEVICE_ID in coordinator.stop_when_timer_done

    await push(_timed_cook_state("from-the-app", "running", 1200, initial=1200))
    assert DEVICE_ID not in coordinator.stop_when_timer_done

    since = len(ws.sent)
    await push(_timed_cook_state("from-the-app", "running", 2, initial=1200))
    await push(_timed_cook_state("from-the-app", "idle", 0, initial=0))
    await hass.async_block_till_done()
    assert not _stops_since(ws, since)
