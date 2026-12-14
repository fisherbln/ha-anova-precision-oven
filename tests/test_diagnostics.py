"""Tests for Anova Precision Oven diagnostics."""
from __future__ import annotations

import json

from custom_components.anova_precision_oven.diagnostics import (
    async_get_config_entry_diagnostics,
)

from .conftest import DEVICE_ID


async def test_diagnostics_redacts_token_and_device_id(hass, setup_oven):
    entry, _, _, _ = setup_oven
    diag = await async_get_config_entry_diagnostics(hass, entry)

    assert diag["coordinator"]["running"] is True
    assert diag["coordinator"]["connected"] is True
    assert diag["coordinator"]["device_count"] == 1
    assert isinstance(diag["coordinator"]["devices"], list)

    dumped = json.dumps(diag)
    assert "anova-test" not in dumped
    assert DEVICE_ID not in dumped
