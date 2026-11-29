"""Tests for service schemas."""

from __future__ import annotations

import pytest
import voluptuous as vol

from custom_components.renson_smartliving import SERVICE_SET_OVERRIDE_SCHEMA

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
