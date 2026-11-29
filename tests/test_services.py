"""Tests for service schemas and handlers."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest
import voluptuous as vol
from homeassistant.core import HomeAssistant

from custom_components.renson_smartliving import (
    SERVICE_SET_OVERRIDE_SCHEMA,
    _async_set_override,
)
from custom_components.renson_smartliving.const import DOMAIN

_VALID_BASE = {
    "entity_id": "climate.living",
    "temperature": 21.0,
}


def test_override_schema_hours_range() -> None:
    """hours accepts 0 (permanent) through 48, rejects outside and non-numeric."""
    for hours in (0, 0.5, 2, 48):
        data = dict(_VALID_BASE, hours=hours)
        assert SERVICE_SET_OVERRIDE_SCHEMA(data)["hours"] == hours
    for hours in (-1, 48.5, "soon"):
        with pytest.raises(vol.Invalid):
            SERVICE_SET_OVERRIDE_SCHEMA(dict(_VALID_BASE, hours=hours))


def test_override_schema_expiration_is_exclusive() -> None:
    """hours / until / permanent are mutually exclusive."""
    with pytest.raises(vol.Invalid):
        SERVICE_SET_OVERRIDE_SCHEMA(
            dict(_VALID_BASE, hours=2, until="23:45:00")
        )
    with pytest.raises(vol.Invalid):
        SERVICE_SET_OVERRIDE_SCHEMA(dict(_VALID_BASE, hours=2, permanent=True))


def _register_climate_entities(hass: HomeAssistant, **entities) -> None:
    hass.data.setdefault(DOMAIN, {}).setdefault("climate_entities", {}).update(
        entities
    )


def _service_call(hass: HomeAssistant, data: dict) -> MagicMock:
    call = MagicMock()
    call.hass = hass
    call.data = data
    return call


async def test_set_override_unknown_entity_raises(
    hass: HomeAssistant,
) -> None:
    """An entity id that is not a renson_smartliving climate entity errors."""
    _register_climate_entities(hass)
    call = _service_call(
        hass,
        {"entity_id": ["climate.ghost"], "temperature": 21.0},
    )
    with pytest.raises(ValueError, match="climate.ghost"):
        await _async_set_override(call)


async def test_set_override_fans_out_to_all_entities(
    hass: HomeAssistant,
) -> None:
    """Every targeted entity gets the override applied."""
    living = MagicMock()
    living.async_apply_override = AsyncMock()
    kitchen = MagicMock()
    kitchen.async_apply_override = AsyncMock()
    _register_climate_entities(hass, **{
        "climate.living": living,
        "climate.kitchen": kitchen,
    })
    call = _service_call(
        hass,
        {
            "entity_id": ["climate.living", "climate.kitchen"],
            "temperature": 21.5,
            "hours": 3,
        },
    )
    await _async_set_override(call)
    living.async_apply_override.assert_awaited_once_with(
        21.5, hours=3, until=None, permanent=False
    )
    kitchen.async_apply_override.assert_awaited_once_with(
        21.5, hours=3, until=None, permanent=False
    )


async def test_set_override_without_expiration_uses_defaults(
    hass: HomeAssistant,
) -> None:
    """No expiration fields: async_apply_override decides the default."""
    living = MagicMock()
    living.async_apply_override = AsyncMock()
    _register_climate_entities(hass, **{"climate.living": living})
    call = _service_call(
        hass,
        {"entity_id": ["climate.living"], "temperature": 20.0},
    )
    await _async_set_override(call)
    living.async_apply_override.assert_awaited_once_with(
        20.0, hours=None, until=None, permanent=False
    )
