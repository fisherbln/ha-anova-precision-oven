"""Config flow for Anova Precision Oven integration."""
from __future__ import annotations

import asyncio
import hashlib
import logging
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlencode

import voluptuous as vol
import websockets
from homeassistant import config_entries
from homeassistant.config_entries import ConfigFlowResult
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util.ssl import get_default_context

from .const import ACCESSORIES_APO, CONF_TOKEN, DOMAIN, WS_ENDPOINT

_LOGGER = logging.getLogger(__name__)

STEP_USER_DATA_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_TOKEN): str,
    }
)


async def validate_token(data: dict[str, Any]) -> dict[str, str]:
    """Validate the user input allows us to connect."""
    token = data[CONF_TOKEN].strip() if isinstance(data.get(CONF_TOKEN), str) else ""

    if not token:
        raise InvalidToken("Token cannot be empty")

    if not token.startswith("anova-"):
        raise InvalidToken("Token must start with 'anova-'")

    if len(token) < 20:
        raise InvalidToken("Token appears to be invalid or too short")

    params = {
        "token": token,
        "supportedAccessories": ACCESSORIES_APO,
    }
    url = f"{WS_ENDPOINT}?{urlencode(params)}"

    try:
        websocket = await asyncio.wait_for(
            websockets.connect(
                url,
                ssl=get_default_context(),
                open_timeout=10,
                close_timeout=5,
            ),
            timeout=10,
        )
        async with websocket:
            await asyncio.wait_for(websocket.recv(), timeout=5)
    except TimeoutError as err:
        _LOGGER.error("Connection timeout during validation")
        raise CannotConnect("Connection timeout") from err
    except websockets.exceptions.InvalidStatus as err:
        status_code = err.response.status_code
        _LOGGER.error("Validation failed with status %s", status_code)
        if status_code in (401, 403):
            raise InvalidAuth("Invalid or expired token") from err
        raise CannotConnect(
            f"Connection failed with status {status_code}"
        ) from err
    except websockets.exceptions.WebSocketException as err:
        _LOGGER.error("WebSocket error during validation: %s", type(err).__name__)
        raise CannotConnect(f"WebSocket error: {type(err).__name__}") from err
    except Exception as err:
        _LOGGER.error("Unexpected error during validation: %s", type(err).__name__)
        raise CannotConnect(f"Unexpected error: {type(err).__name__}") from err

    return {"title": "Anova Precision Oven", CONF_TOKEN: token}


class ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Anova Precision Oven."""

    VERSION = 1

    async def _async_validate_input(
        self, user_input: dict[str, Any]
    ) -> tuple[dict[str, str] | None, dict[str, str]]:
        """Validate token input and map errors to translation keys."""
        errors: dict[str, str] = {}
        try:
            info = await validate_token(user_input)
        except InvalidToken:
            errors["base"] = "invalid_token"
        except InvalidAuth:
            errors["base"] = "invalid_auth"
        except CannotConnect:
            errors["base"] = "cannot_connect"
        except Exception:
            _LOGGER.exception("Unexpected exception")
            errors["base"] = "unknown"
        else:
            return info, errors
        return None, errors

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle the initial step."""
        errors: dict[str, str] = {}

        if user_input is not None:
            info, errors = await self._async_validate_input(user_input)
            if info is not None:
                token = info[CONF_TOKEN]
                token_hash = hashlib.sha256(token.encode()).hexdigest()[:16]
                await self.async_set_unique_id(token_hash)
                self._abort_if_unique_id_configured()

                return self.async_create_entry(
                    title=info["title"],
                    data={CONF_TOKEN: token},
                )

        return self.async_show_form(
            step_id="user", data_schema=STEP_USER_DATA_SCHEMA, errors=errors
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Handle re-authentication when the token is rejected."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Prompt for a replacement Personal Access Token."""
        errors: dict[str, str] = {}

        if user_input is not None:
            info, errors = await self._async_validate_input(user_input)
            if info is not None:
                return self.async_update_reload_and_abort(
                    self._get_reauth_entry(),
                    data_updates={CONF_TOKEN: info[CONF_TOKEN]},
                )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=STEP_USER_DATA_SCHEMA,
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle reconfiguring the Personal Access Token."""
        errors: dict[str, str] = {}

        if user_input is not None:
            info, errors = await self._async_validate_input(user_input)
            if info is not None:
                return self.async_update_reload_and_abort(
                    self._get_reconfigure_entry(),
                    data_updates={CONF_TOKEN: info[CONF_TOKEN]},
                )

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=STEP_USER_DATA_SCHEMA,
            errors=errors,
        )


class InvalidToken(HomeAssistantError):
    """Error to indicate the token format is invalid."""


class InvalidAuth(HomeAssistantError):
    """Error to indicate the API rejected the token."""


class CannotConnect(HomeAssistantError):
    """Error to indicate we cannot connect."""
