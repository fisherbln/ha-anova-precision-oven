"""Tests for WebSocket error handling, token redaction, and reconnect logic."""
from __future__ import annotations

import asyncio
import logging
from unittest.mock import MagicMock, patch

import pytest
import websockets
from homeassistant.exceptions import HomeAssistantError
from pytest_homeassistant.common import MockConfigEntry
from websockets.datastructures import Headers
from websockets.http11 import Response

from custom_components.anova_precision_oven.const import CONF_TOKEN, DOMAIN
from custom_components.anova_precision_oven.coordinator import (
    AnovaOvenCoordinator,
    _TokenRedactFilter,
)


async def test_rejected_token_logs_auth_failure(hass, caplog):
    coordinator = AnovaOvenCoordinator(hass, "anova-bad")
    coordinator._running = True
    rejected = websockets.exceptions.InvalidStatus(
        Response(401, "Unauthorized", Headers())
    )

    async def fake_sleep(_delay):
        coordinator._running = False

    with (
        patch("websockets.connect", side_effect=rejected),
        patch(
            "custom_components.anova_precision_oven.coordinator.asyncio.sleep",
            fake_sleep,
        ),
    ):
        await coordinator._listen_websocket()
    assert "Authentication failed (401)" in caplog.text
    assert "anova-bad" not in caplog.text
    await coordinator.stop_websocket()


async def test_rejected_token_with_config_entry_starts_reauth(hass):
    entry = MockConfigEntry(
        domain=DOMAIN, data={CONF_TOKEN: "anova-bad"}, unique_id="uid"
    )
    entry.add_to_hass(hass)
    coordinator = AnovaOvenCoordinator(hass, "anova-bad", entry)
    coordinator._running = True
    rejected = websockets.exceptions.InvalidStatus(
        Response(403, "Forbidden", Headers())
    )

    with (
        patch("websockets.connect", side_effect=rejected),
        patch.object(entry, "async_start_reauth") as start_reauth,
    ):
        await coordinator._listen_websocket()

    start_reauth.assert_called_once_with(hass)
    assert not coordinator.running
    await coordinator.stop_websocket()


def test_redact_filter_handles_mapping_exceptions_and_tracebacks():
    token = "anova-secret-123"
    flt = _TokenRedactFilter(token)

    record_map = logging.LogRecord(
        "x", logging.DEBUG, __file__, 1, "data %(a)s", ({"a": token},), None
    )
    assert flt.filter(record_map)
    assert record_map.getMessage() == "data [REDACTED]"

    exc = RuntimeError(f"wss://devices.anovaculinary.io?token={token}")
    record_exc_arg = logging.LogRecord(
        "x", logging.ERROR, __file__, 1, "failed: %s", (exc,), None
    )
    assert flt.filter(record_exc_arg)
    assert token not in record_exc_arg.getMessage()
    assert "[REDACTED]" in record_exc_arg.getMessage()

    try:
        raise RuntimeError(f"url had {token}")
    except RuntimeError as err:
        record_tb = logging.LogRecord(
            "x",
            logging.ERROR,
            __file__,
            1,
            "boom",
            None,
            (type(err), err, err.__traceback__),
        )
    assert flt.filter(record_tb)
    assert token not in (record_tb.exc_text or "")
    assert "[REDACTED]" in (record_tb.exc_text or "")


async def test_disconnect_clears_websocket_and_fails_pending_command(hass):
    coordinator = AnovaOvenCoordinator(hass, "anova-test")
    coordinator._running = True

    class _ClosingWebSocket:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def send(self, _raw):
            return None

        def __aiter__(self):
            return self

        async def __anext__(self):
            await asyncio.sleep(0)
            raise StopAsyncIteration

    sleeps: list[float] = []

    async def fake_sleep(delay):
        sleeps.append(delay)
        coordinator._running = False

    with (
        patch("websockets.connect", return_value=_ClosingWebSocket()),
        patch(
            "custom_components.anova_precision_oven.coordinator.asyncio.sleep",
            fake_sleep,
        ),
    ):
        await coordinator._listen_websocket()

    assert coordinator.websocket is None
    assert not coordinator.connected
    assert not coordinator.last_update_success
    assert sleeps == [5]
    await coordinator.stop_websocket()


async def test_pending_command_fails_immediately_on_disconnect(hass):
    coordinator = AnovaOvenCoordinator(hass, "anova-test")
    coordinator._running = True
    fake_ws = MagicMock()

    async def fake_send(_raw):
        coordinator._fail_pending_commands(HomeAssistantError("WebSocket disconnected"))

    fake_ws.send = fake_send
    coordinator.websocket = fake_ws

    with pytest.raises(HomeAssistantError, match="WebSocket disconnected"):
        await coordinator.send_command("dev1", "CMD_APO_STOP")
    await coordinator.stop_websocket()


def test_handle_response_ignores_mismatched_request_id(hass):
    coordinator = AnovaOvenCoordinator(hass, "anova-test")
    loop = hass.loop
    future = loop.create_future()
    coordinator._pending["req-1"] = future

    coordinator._handle_response(
        {"command": "RESPONSE", "requestId": "other-client", "payload": {"status": "ok"}}
    )
    assert not future.done()

    coordinator._handle_response(
        {"command": "RESPONSE", "payload": {"status": "ok"}}
    )
    assert future.done()
    assert future.result() == {"status": "ok"}
