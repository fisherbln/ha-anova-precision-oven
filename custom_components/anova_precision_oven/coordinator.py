"""Data update coordinator for Anova Precision Oven."""
from __future__ import annotations

import asyncio
import json
import logging
import uuid
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode

import websockets
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util.ssl import get_default_context
from websockets.exceptions import WebSocketException

from .const import (
    ACCESSORIES_APO,
    CMD_APO_START,
    CMD_APO_STOP,
    DOMAIN,
    EVENT_APO_STATE,
    EVENT_APO_WIFI_LIST,
    OVEN_MODEL_NAMES,
    RESPONSE,
    RESPONSE_TIMEOUT,
    WS_ENDPOINT,
    WS_MAX_MESSAGE_SIZE,
    WS_RECONNECT_MAX_DELAY,
    WS_RECONNECT_MIN_DELAY,
)

_LOGGER = logging.getLogger(__name__)

_REDACTED = "[REDACTED]"
_EXC_FORMATTER = logging.Formatter()

_INTEGRATION_LOGGER_NAMES = (
    "custom_components.anova_precision_oven",
    "custom_components.anova_precision_oven.coordinator",
    "custom_components.anova_precision_oven.config_flow",
    "custom_components.anova_precision_oven.sensor",
    "custom_components.anova_precision_oven.binary_sensor",
    "custom_components.anova_precision_oven.climate",
    "custom_components.anova_precision_oven.switch",
    "custom_components.anova_precision_oven.entity",
    "custom_components.anova_precision_oven.diagnostics",
    "custom_components.anova_precision_oven.cook",
    "custom_components.anova_precision_oven.event",
    "custom_components.anova_precision_oven.services",
)


def _redact_arg(value: Any, token: str) -> Any:
    """Redact token occurrences from strings and exception arguments."""
    if isinstance(value, str):
        return value.replace(token, _REDACTED) if token in value else value
    if isinstance(value, BaseException):
        text = str(value)
        if token in text:
            return f"{type(value).__name__}: {text.replace(token, _REDACTED)}"
    return value


class _TokenRedactFilter(logging.Filter):
    """Redact the Anova token from log records.

    Defense-in-depth against transport-layer exceptions whose repr or
    traceback may include the token-bearing WebSocket URL. Installed on
    each integration logger because logging filters do not propagate to
    child loggers.
    """

    def __init__(self, token: str) -> None:
        super().__init__()
        self._token = token

    def filter(self, record: logging.LogRecord) -> bool:
        token = self._token
        if not token:
            return True
        try:
            if isinstance(record.msg, str) and token in record.msg:
                record.msg = record.msg.replace(token, _REDACTED)
            if isinstance(record.args, tuple):
                record.args = tuple(_redact_arg(arg, token) for arg in record.args)
            elif isinstance(record.args, dict):
                # logging passes a lone mapping argument through as a dict
                record.args = {
                    key: _redact_arg(value, token)
                    for key, value in record.args.items()
                }
            if record.exc_info and not record.exc_text:
                record.exc_text = _EXC_FORMATTER.formatException(record.exc_info)
            if isinstance(record.exc_text, str) and token in record.exc_text:
                record.exc_text = record.exc_text.replace(token, _REDACTED)
        except Exception:  # noqa: BLE001, S110 - filter must never break logging
            pass
        return True


class AnovaOvenCoordinator(DataUpdateCoordinator[dict[str, dict[str, Any]]]):
    """Coordinator to manage Anova Oven WebSocket connection and data updates."""

    def __init__(
        self,
        hass: HomeAssistant,
        token: str,
        config_entry: AnovaOvenConfigEntry | None = None,
    ) -> None:
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            config_entry=config_entry,
        )
        self.token = token
        self.websocket: Any = None
        self.devices: dict[str, dict[str, Any]] = {}
        self._running = False
        self._listen_task: asyncio.Task[None] | None = None
        self._pending: dict[str, asyncio.Future[dict[str, Any]]] = {}
        self._reauth_triggered = False
        # Devices whose running cook should be stopped when its timer ends
        self.stop_when_timer_done: set[str] = set()
        # cookId of the last cook Home Assistant started on each device, so a
        # cook replaced by HA (new start, temperature change) keeps its
        # stop-after-timer request while one started elsewhere drops it
        self._started_cook_ids: dict[str, str] = {}

        self._log_filter = _TokenRedactFilter(token)
        for name in _INTEGRATION_LOGGER_NAMES:
            logging.getLogger(name).addFilter(self._log_filter)

    @property
    def running(self) -> bool:
        """Return True when the WebSocket listener is active."""
        return self._running

    @property
    def connected(self) -> bool:
        """Return True when the WebSocket connection is open."""
        return self._running and self.websocket is not None

    def _build_connection_url(self) -> str:
        """Build the WebSocket connection URL."""
        params = {
            "token": self.token,
            "supportedAccessories": ACCESSORIES_APO,
        }
        return f"{WS_ENDPOINT}?{urlencode(params)}"

    async def _async_update_data(self) -> dict[str, dict[str, Any]]:
        """Return cached WebSocket data (push integration)."""
        return self.devices

    async def start_websocket(self) -> None:
        """Start the WebSocket connection and listener."""
        if self._running:
            return

        self._running = True
        if self.config_entry is not None:
            self._listen_task = self.config_entry.async_create_background_task(
                self.hass,
                self._listen_websocket(),
                "anova_precision_oven_websocket",
            )
        else:
            self._listen_task = self.hass.async_create_background_task(
                self._listen_websocket(),
                "anova_precision_oven_websocket",
            )

    def _fail_pending_commands(self, error: Exception) -> None:
        """Reject any in-flight command futures immediately."""
        for future in self._pending.values():
            if not future.done():
                future.set_exception(error)
        self._pending.clear()

    async def stop_websocket(self) -> None:
        """Stop the WebSocket connection."""
        self._running = False
        self._fail_pending_commands(HomeAssistantError("WebSocket disconnected"))
        try:
            if self._listen_task:
                self._listen_task.cancel()
                try:
                    await self._listen_task
                except asyncio.CancelledError:
                    pass
                self._listen_task = None
            if self.websocket:
                try:
                    await self.websocket.close()
                except Exception:
                    _LOGGER.debug("Error closing WebSocket", exc_info=True)
                self.websocket = None
        finally:
            for name in _INTEGRATION_LOGGER_NAMES:
                logging.getLogger(name).removeFilter(self._log_filter)

    async def _listen_websocket(self) -> None:
        """Listen to WebSocket messages with automatic reconnection."""
        reconnect_delay = WS_RECONNECT_MIN_DELAY
        ssl_context = get_default_context()

        while self._running:
            try:
                url = self._build_connection_url()
                _LOGGER.debug("Connecting to Anova WebSocket API")

                try:
                    websocket = await asyncio.wait_for(
                        websockets.connect(
                            url,
                            ssl=ssl_context,
                            open_timeout=10,
                            close_timeout=5,
                            max_size=WS_MAX_MESSAGE_SIZE,
                        ),
                        timeout=15,
                    )
                except TimeoutError:
                    _LOGGER.error("WebSocket connection timed out after 15 seconds")
                    self.async_set_update_error(
                        UpdateFailed("WebSocket connection timed out")
                    )
                    await asyncio.sleep(reconnect_delay)
                    reconnect_delay = min(reconnect_delay * 2, WS_RECONNECT_MAX_DELAY)
                    continue
                except websockets.exceptions.InvalidStatus as err:
                    status_code = err.response.status_code
                    _LOGGER.error(
                        "WebSocket connection rejected with status %s",
                        status_code,
                    )
                    self.async_set_update_error(
                        UpdateFailed(f"WebSocket rejected ({status_code})")
                    )
                    if status_code in (401, 403):
                        _LOGGER.error(
                            "Authentication failed (%s) -- check your token",
                            status_code,
                        )
                        if self.config_entry is not None:
                            if not self._reauth_triggered:
                                self._reauth_triggered = True
                                self.config_entry.async_start_reauth(self.hass)
                            self._running = False
                            break
                    await asyncio.sleep(reconnect_delay)
                    reconnect_delay = min(reconnect_delay * 2, WS_RECONNECT_MAX_DELAY)
                    continue
                except Exception as err:  # noqa: BLE001
                    _LOGGER.error(
                        "Failed to establish WebSocket connection: %s",
                        type(err).__name__,
                    )
                    self.async_set_update_error(
                        UpdateFailed(f"Connection failed: {type(err).__name__}")
                    )
                    await asyncio.sleep(reconnect_delay)
                    reconnect_delay = min(reconnect_delay * 2, WS_RECONNECT_MAX_DELAY)
                    continue

                async with websocket:
                    self.websocket = websocket
                    try:
                        _LOGGER.debug("Connected to Anova WebSocket API")

                        async for message in websocket:
                            if not self._running:
                                break
                            reconnect_delay = WS_RECONNECT_MIN_DELAY
                            await self._handle_message(message)
                    finally:
                        self.websocket = None
                        self._fail_pending_commands(
                            HomeAssistantError("WebSocket disconnected")
                        )
                        if self._running:
                            self.async_set_update_error(
                                UpdateFailed("WebSocket disconnected")
                            )

                if self._running:
                    _LOGGER.debug(
                        "WebSocket closed cleanly; reconnecting in %ss",
                        reconnect_delay,
                    )
                    await asyncio.sleep(reconnect_delay)
                    reconnect_delay = min(reconnect_delay * 2, WS_RECONNECT_MAX_DELAY)

            except WebSocketException as err:
                _LOGGER.error(
                    "WebSocket connection error: %s", type(err).__name__
                )
                self.async_set_update_error(
                    UpdateFailed(f"WebSocket error: {type(err).__name__}")
                )
                if self._running:
                    await asyncio.sleep(reconnect_delay)
                    reconnect_delay = min(reconnect_delay * 2, WS_RECONNECT_MAX_DELAY)
            except asyncio.CancelledError:
                break
            except Exception as err:  # noqa: BLE001
                _LOGGER.error(
                    "Unexpected error in WebSocket listener: %s", type(err).__name__
                )
                self.async_set_update_error(
                    UpdateFailed(f"WebSocket error: {type(err).__name__}")
                )
                if self._running:
                    await asyncio.sleep(reconnect_delay)
                    reconnect_delay = min(reconnect_delay * 2, WS_RECONNECT_MAX_DELAY)

    def _sync_device_registry(self, device_id: str) -> None:
        """Keep the device registry synced with late-arriving info or firmware updates."""
        if self.config_entry is None:
            return
        dev_reg = dr.async_get(self.hass)
        device = dev_reg.async_get_device_by_identifier(
            (DOMAIN, device_id), self.config_entry.entry_id
        )
        if device is None:
            return

        info = self.get_device_info(device_id)
        state = self.get_device_state(device_id)
        sys_info = state.get("systemInfo") if isinstance(state, dict) else None

        updates: dict[str, Any] = {}
        if isinstance(info, dict):
            if (name := info.get("name")) and name != device.name:
                updates["name"] = name
            if device_type := info.get("type"):
                model = OVEN_MODEL_NAMES.get(device_type, device_type)
                if model != device.model:
                    updates["model"] = model
                if device_type != device.model_id:
                    updates["model_id"] = device_type

        if isinstance(sys_info, dict):
            if (fw := sys_info.get("firmwareVersion")) and fw != device.sw_version:
                updates["sw_version"] = fw
            if (hw := sys_info.get("hardwareVersion")) and hw != device.hw_version:
                updates["hw_version"] = hw

        if updates:
            dev_reg.async_update_device(device.id, **updates)

    async def _handle_message(self, message: str) -> None:
        """Handle incoming WebSocket messages."""
        try:
            if len(message) > WS_MAX_MESSAGE_SIZE:
                _LOGGER.warning(
                    "Received oversized message (%d bytes), ignoring", len(message)
                )
                return

            data = json.loads(message)

            if not isinstance(data, dict):
                _LOGGER.warning("Received invalid message format (not a dict)")
                return

            command = data.get("command")
            if not command:
                _LOGGER.debug("Received message without command field")
                return

            if command == RESPONSE or command.startswith(f"{RESPONSE}_"):
                self._handle_response(data)
                return

            if command == EVENT_APO_WIFI_LIST:
                devices = data.get("payload", [])
                if not isinstance(devices, list):
                    _LOGGER.warning("Invalid payload format for WIFI_LIST event")
                    return

                for device in devices:
                    if not isinstance(device, dict):
                        continue

                    device_id = device.get("cookerId")
                    if not device_id:
                        continue

                    is_new = device_id not in self.devices
                    if is_new:
                        self.devices[device_id] = {"state": {}}
                    self.devices[device_id]["info"] = device

                    if is_new:
                        _LOGGER.info(
                            "Discovered device: %s (%s)",
                            device.get("name", "Unknown"),
                            device_id,
                        )
                    else:
                        self._sync_device_registry(device_id)

                if devices:
                    self.async_set_updated_data(self.devices)

            elif command == EVENT_APO_STATE:
                payload = data.get("payload", {})
                if not isinstance(payload, dict):
                    _LOGGER.warning("Invalid payload format for STATE event")
                    return

                device_id = payload.get("cookerId")

                if not device_id:
                    _LOGGER.warning(
                        "Received state update without cookerId, cannot identify device"
                    )
                    return

                if device_id not in self.devices:
                    _LOGGER.debug(
                        "Received state for unknown device %s, initializing", device_id
                    )
                    self.devices[device_id] = {}

                actual_state = payload.get("state", {})
                if not isinstance(actual_state, dict):
                    _LOGGER.warning("Invalid state format for device %s", device_id)
                    return

                previous = self.devices[device_id].get("state") or {}
                self._track_timer(device_id, previous, actual_state)
                self.devices[device_id]["state"] = actual_state
                self._sync_device_registry(device_id)
                self.async_set_updated_data(self.devices)

        except json.JSONDecodeError as err:
            _LOGGER.warning("Failed to decode WebSocket message: %s", err)
        except Exception as err:
            _LOGGER.error(
                "Error handling WebSocket message: %s", type(err).__name__
            )
            _LOGGER.debug("Message handling error details", exc_info=True)

    def _track_timer(
        self, device_id: str, previous: dict[str, Any], current: dict[str, Any]
    ) -> None:
        """Count finished timers and stop the oven afterwards if asked to.

        The oven's timer counts down while "running" and then resets to idle
        0/0 without reporting "completed", and the cook keeps heating, so a
        finished timer is a running timer that resets mid-cook within the same
        cook session.
        """
        device = self.devices[device_id]
        mode = (current.get("state") or {}).get("mode")
        if mode in (None, "idle"):
            self.stop_when_timer_done.discard(device_id)
            return

        prev_cook = previous.get("cook") if isinstance(previous.get("cook"), dict) else {}
        curr_cook = current.get("cook") if isinstance(current.get("cook"), dict) else {}
        prev_cook_id = prev_cook.get("cookId")
        curr_cook_id = curr_cook.get("cookId")
        if prev_cook_id and curr_cook_id and prev_cook_id != curr_cook_id:
            if curr_cook_id != self._started_cook_ids.get(device_id):
                # Replaced by a cook started outside Home Assistant (e.g. the
                # Anova app): the stop request belonged to the old cook
                self.stop_when_timer_done.discard(device_id)
            return

        prev_timer = (previous.get("nodes") or {}).get("timer") or {}
        curr_timer = (current.get("nodes") or {}).get("timer") or {}
        was = prev_timer.get("mode")
        now = curr_timer.get("mode")
        now_current = curr_timer.get("current", 0)
        now_initial = curr_timer.get("initial", 0)
        if (
            was != "running"
            or now in ("running", "paused")
            or now_current != 0
            or now_initial != 0
        ):
            return

        device["timer_finished_count"] = device.get("timer_finished_count", 0) + 1
        if device_id in self.stop_when_timer_done:
            self.stop_when_timer_done.discard(device_id)
            self.hass.async_create_task(self._async_stop_after_timer(device_id))

    async def _async_stop_after_timer(self, device_id: str) -> None:
        _LOGGER.info("Timer finished; stopping the oven as requested")
        try:
            await self.send_command(device_id, CMD_APO_STOP)
        except Exception as err:  # noqa: BLE001 - logged for the user
            _LOGGER.error("Could not stop the oven after its timer: %s", err)

    def _handle_response(self, data: dict[str, Any]) -> None:
        """Resolve the pending command a RESPONSE message answers."""
        _LOGGER.debug("Command response: %s", json.dumps(data))
        request_id = data.get("requestId")
        if request_id:
            future = self._pending.get(request_id)
        elif len(self._pending) == 1:
            # Response without a requestId: only one command is in flight,
            # so it must be the answer to that one.
            future = next(iter(self._pending.values()))
        else:
            future = None

        if future is not None and not future.done():
            payload = data.get("payload")
            future.set_result(payload if isinstance(payload, dict) else {})

    async def send_command(
        self, device_id: str, command: str, payload: dict[str, Any] | None = None
    ) -> None:
        """Send a command to a device and check the oven's response.

        Raises HomeAssistantError if disconnected or if the oven rejects the
        command. If no response arrives within RESPONSE_TIMEOUT the command is
        assumed to have gone through (not every command is answered).
        """
        if not self.websocket:
            raise HomeAssistantError("WebSocket not connected")

        if not device_id or not isinstance(device_id, str):
            raise HomeAssistantError("Invalid device_id")

        if not command or not isinstance(command, str):
            raise HomeAssistantError("Invalid command")

        if payload is not None and not isinstance(payload, dict):
            raise HomeAssistantError("Invalid payload format")

        if command == CMD_APO_START and payload and payload.get("cookId"):
            # Recorded before sending: the oven's state message with the new
            # cookId can arrive before its RESPONSE does
            self._started_cook_ids[device_id] = payload["cookId"]

        request_id = str(uuid.uuid4())
        message: dict[str, Any] = {
            "command": command,
            "requestId": request_id,
            "payload": {
                "id": device_id,
                "type": command,
            },
        }

        if payload:
            message["payload"]["payload"] = payload

        future: asyncio.Future[dict[str, Any]] = (
            asyncio.get_running_loop().create_future()
        )
        self._pending[request_id] = future
        try:
            await self.websocket.send(json.dumps(message))
            _LOGGER.debug("Sent command %s to device %s", command, device_id)
            try:
                response = await asyncio.wait_for(future, RESPONSE_TIMEOUT)
            except TimeoutError:
                _LOGGER.debug("No response to %s within %ss", command, RESPONSE_TIMEOUT)
                return
        except HomeAssistantError:
            raise
        except WebSocketException as err:
            _LOGGER.error(
                "Failed to send command %s: %s", command, type(err).__name__
            )
            raise HomeAssistantError(
                f"Failed to send command: {type(err).__name__}"
            ) from err
        except Exception as err:
            _LOGGER.error(
                "Unexpected error sending command %s: %s",
                command,
                type(err).__name__,
            )
            raise HomeAssistantError(
                f"Unexpected error: {type(err).__name__}"
            ) from err
        finally:
            self._pending.pop(request_id, None)

        status = str(response.get("status", "")).lower()
        if status in ("error", "failed", "failure"):
            error = response.get("error") or response.get("message") or response
            raise HomeAssistantError(f"Oven rejected {command}: {error}")

    def get_device_state(self, device_id: str) -> dict[str, Any] | None:
        """Get device state by ID."""
        device = self.devices.get(device_id)
        if device:
            return device.get("state")
        return None

    def get_device_info(self, device_id: str) -> dict[str, Any] | None:
        """Get device info by ID."""
        device = self.devices.get(device_id)
        if device:
            return device.get("info")
        return None


@dataclass
class AnovaOvenRuntimeData:
    """Runtime data stored on the config entry."""

    coordinator: AnovaOvenCoordinator


AnovaOvenConfigEntry = ConfigEntry[AnovaOvenRuntimeData]
