"""Tests for the Anova Precision Oven config, reauth, and reconfigure flows."""
from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest
import websockets
from homeassistant import config_entries
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant.common import MockConfigEntry
from websockets.datastructures import Headers
from websockets.http11 import Response

from custom_components.anova_precision_oven.const import CONF_TOKEN, DOMAIN

VALID_TOKEN = "anova-valid-token-1234567890"
UPDATED_TOKEN = "anova-updated-token-1234567890"


class _DummyWebSocket:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def recv(self):
        return "{}"


async def test_user_flow_success(hass):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"

    with (
        patch(
            "custom_components.anova_precision_oven.config_flow.websockets.connect",
            new=AsyncMock(return_value=_DummyWebSocket()),
        ),
        patch(
            "custom_components.anova_precision_oven.async_setup_entry",
            return_value=True,
        ),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_TOKEN: f"  {VALID_TOKEN}  "},
        )

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Anova Precision Oven"
    assert result["data"] == {CONF_TOKEN: VALID_TOKEN}


@pytest.mark.parametrize(
    "token",
    ["", "bad-prefix-token-123456", "anova-short"],
)
async def test_user_flow_invalid_token_format(hass, token):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"],
        {CONF_TOKEN: token},
    )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_token"}


@pytest.mark.parametrize("status_code", [401, 403])
async def test_user_flow_rejected_token_shows_invalid_auth(hass, status_code):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    rejected = websockets.exceptions.InvalidStatus(
        Response(status_code, "Rejected", Headers())
    )
    with patch(
        "custom_components.anova_precision_oven.config_flow.websockets.connect",
        side_effect=rejected,
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_TOKEN: VALID_TOKEN},
        )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_auth"}


async def test_user_flow_cannot_connect(hass):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    with patch(
        "custom_components.anova_precision_oven.config_flow.websockets.connect",
        side_effect=TimeoutError,
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_TOKEN: VALID_TOKEN},
        )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect"}


async def test_user_flow_already_configured(hass):
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    with (
        patch(
            "custom_components.anova_precision_oven.config_flow.websockets.connect",
            new=AsyncMock(return_value=_DummyWebSocket()),
        ),
        patch(
            "custom_components.anova_precision_oven.async_setup_entry",
            return_value=True,
        ),
    ):
        first = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_TOKEN: VALID_TOKEN}
        )
    assert first["type"] is FlowResultType.CREATE_ENTRY

    second = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    with patch(
        "custom_components.anova_precision_oven.config_flow.websockets.connect",
        new=AsyncMock(return_value=_DummyWebSocket()),
    ):
        second = await hass.config_entries.flow.async_configure(
            second["flow_id"], {CONF_TOKEN: VALID_TOKEN}
        )
    assert second["type"] is FlowResultType.ABORT
    assert second["reason"] == "already_configured"


async def test_reauth_flow_updates_token(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_TOKEN: VALID_TOKEN},
        unique_id="existing-uid",
    )
    entry.add_to_hass(hass)

    result = await entry.start_reauth_flow(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reauth_confirm"

    with (
        patch(
            "custom_components.anova_precision_oven.config_flow.websockets.connect",
            new=AsyncMock(return_value=_DummyWebSocket()),
        ),
        patch(
            "custom_components.anova_precision_oven.async_setup_entry",
            new=AsyncMock(return_value=True),
        ),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_TOKEN: UPDATED_TOKEN},
        )
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_successful"
    assert entry.data[CONF_TOKEN] == UPDATED_TOKEN


async def test_reconfigure_flow_updates_token(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={CONF_TOKEN: VALID_TOKEN},
        unique_id="existing-uid",
    )
    entry.add_to_hass(hass)

    result = await entry.start_reconfigure_flow(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"

    with (
        patch(
            "custom_components.anova_precision_oven.config_flow.websockets.connect",
            new=AsyncMock(return_value=_DummyWebSocket()),
        ),
        patch(
            "custom_components.anova_precision_oven.async_setup_entry",
            new=AsyncMock(return_value=True),
        ),
    ):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"],
            {CONF_TOKEN: UPDATED_TOKEN},
        )
        await hass.async_block_till_done()

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_TOKEN] == UPDATED_TOKEN
