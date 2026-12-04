from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, time
from unittest.mock import AsyncMock, MagicMock

from freezegun.api import FrozenDateTimeFactory

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util
from homeassistant.components.climate import (
    PRESET_AWAY,
    PRESET_NONE,
    HVACAction,
    HVACMode,
)

from custom_components.renson_smartliving.climate import (
    OpenMoticsClimate,
    create_entities,
    seconds_to_time,
    time_to_seconds,
)
from custom_components.renson_smartliving.const import (
    CONF_PRESET_EXPIRATION_HOURS,
    PRESET_AUTO,
)
from custom_components.renson_smartliving.coordinator import OpenMoticsCoordinator
from tests.fixtures import (
    SAMPLE_THERMOSTAT_EVENT,
    SAMPLE_THERMOSTATS,
    make_naming,
)


def _make_climate(
    coordinator: OpenMoticsCoordinator, thermostat_id: int = 0
) -> OpenMoticsClimate:
    return OpenMoticsClimate(
        coordinator=coordinator,
        naming=make_naming("climate", unique_id=f"t{thermostat_id}", name="Living"),
        thermostat_id=thermostat_id,
    )


def _load_status(coordinator: OpenMoticsCoordinator) -> None:
    coordinator.handle_full_update(
        {
            "output_status": [],
            "shutter_status": {},
            "THERMOSTAT_CONTROL": SAMPLE_THERMOSTATS,
        }
    )


async def test_create_entities_skips_unnamed(
    coordinator: OpenMoticsCoordinator,
) -> None:
    """Thermostats without a name are not exposed."""
    coordinator.thermostats = [
        {"id": 0, "name": "Living", "room": 2, "status": {}},
        {"id": 1, "name": "", "room": 3, "status": {}},
    ]
    entities = create_entities(coordinator)
    assert len(entities) == 1
    assert entities[0]._thermostat_id == 0


async def test_initial_state_from_control_list(
    coordinator: OpenMoticsCoordinator,
) -> None:
    """The REST control list seeds the entity state (lowercase values)."""
    _load_status(coordinator)
    climate = _make_climate(coordinator)

    assert climate.current_temperature == 19.0
    assert climate.target_temperature == 18.0
    assert climate.hvac_mode == HVACMode.HEAT
    assert climate.hvac_action == HVACAction.HEATING
    assert climate.preset_mode == PRESET_AUTO

    off = _make_climate(coordinator, thermostat_id=1)
    assert off.hvac_mode == HVACMode.OFF
    assert off.hvac_action == HVACAction.OFF
    assert off.preset_mode == PRESET_NONE
    assert off.hvac_action != HVACAction.IDLE


async def test_ws_event_updates_state(coordinator: OpenMoticsCoordinator) -> None:
    """A THERMOSTAT_CHANGE event updates the entity (uppercase values)."""
    _load_status(coordinator)
    climate = _make_climate(coordinator)

    coordinator.apply_event(SAMPLE_THERMOSTAT_EVENT)

    state = coordinator.get_thermostat_state(0)
    assert state["active_preset"] == "override"
    assert state["state"] == "on"
    assert climate.target_temperature == 20.0
    assert climate.preset_mode == PRESET_NONE
    assert climate.hvac_action == HVACAction.HEATING


async def test_set_temperature_sends_expiration(
    coordinator: OpenMoticsCoordinator,
    freezer: FrozenDateTimeFactory,
    ha_utc: None,
) -> None:
    """set_temperature PUTs the setpoint with a +2h preset expiration."""
    _load_status(coordinator)
    climate = _make_climate(coordinator)
    coordinator.client = MagicMock()
    coordinator.client.set_thermostat_control = AsyncMock()

    # 11:00 UTC + 2h default = 13:00 UTC = 14:00 gateway (Brussels)
    freezer.move_to(datetime(2026, 1, 15, 11, 0, tzinfo=UTC))
    await climate.async_set_temperature(temperature=21.5)

    args = coordinator.client.set_thermostat_control.call_args
    thermostat_id, payload = args.args
    assert thermostat_id == 0
    assert payload["setpoint"] == 21.5
    assert payload["preset_expiration"] == "2026-01-15T14:00:00"


async def test_set_hvac_mode(coordinator: OpenMoticsCoordinator) -> None:
    """HVAC mode maps to state on/off."""
    _load_status(coordinator)
    climate = _make_climate(coordinator)
    coordinator.client = MagicMock()
    coordinator.client.set_thermostat_control = AsyncMock()

    await climate.async_set_hvac_mode(HVACMode.OFF)
    assert coordinator.client.set_thermostat_control.call_args.args[1] == {
        "state": "off"
    }

    await climate.async_set_hvac_mode(HVACMode.HEAT)
    assert coordinator.client.set_thermostat_control.call_args.args[1] == {
        "state": "on"
    }


async def test_set_preset_mode(coordinator: OpenMoticsCoordinator) -> None:
    """AUTO restores the schedule; other presets have no expiration."""
    _load_status(coordinator)
    climate = _make_climate(coordinator)
    coordinator.client = MagicMock()
    coordinator.client.set_thermostat_control = AsyncMock()

    await climate.async_set_preset_mode(PRESET_AUTO)
    assert coordinator.client.set_thermostat_control.call_args.args[1] == {
        "active_preset": "auto"
    }

    await climate.async_set_preset_mode(PRESET_AWAY)
    assert coordinator.client.set_thermostat_control.call_args.args[1] == {
        "active_preset": "away",
        "preset_expiration": None,
    }


async def test_climate_limits() -> None:
    """The entity enforces the OpenMotics setpoint range."""
    climate = _make_climate(MagicMock())
    assert climate.min_temp == 6
    assert climate.max_temp == 32
    assert climate.target_temperature_step == 0.5
    assert climate.hvac_modes == [HVACMode.OFF, HVACMode.HEAT]


async def test_extra_state_attributes(coordinator: OpenMoticsCoordinator) -> None:
    """Schedule, away temperature and lead time are exposed as attributes."""
    _load_status(coordinator)
    climate = _make_climate(coordinator)
    coordinator.thermostats = [
        {
            "id": 0,
            "name": "Living",
            "room": 2,
            "away_heating": 13.0,
            "early_heating": 30,
            "heating_schedule": {
                "mon": {"0": 14, "25200": 19},
                "tue": {"0": 14, "25200": 19},
            },
        }
    ]
    attrs = climate.extra_state_attributes
    assert attrs["away_temperature"] == 13.0
    assert attrs["lead_time"] == 30
    assert attrs["heating_schedule"]["mon"] == {"00:00": 14, "07:00": 19}


async def test_override_expiration_attribute_is_utc(
    coordinator: OpenMoticsCoordinator,
) -> None:
    """The gateway wall-clock expiration is exposed as an aware UTC datetime."""
    _load_status(coordinator)
    climate = _make_climate(coordinator)
    # A THERMOSTAT_CHANGE carrying a gateway wall-clock expiration.
    event = {
        "type": "THERMOSTAT_CHANGE",
        "data": {
            "id": 0,
            "status": {
                **SAMPLE_THERMOSTAT_EVENT["data"]["status"],
                "preset_expiration": "2026-01-15T14:00:00",
            },
        },
    }
    coordinator.apply_event(event)

    attrs = climate.extra_state_attributes
    # 14:00 gateway (Brussels) = 13:00 UTC
    assert attrs["override_expiration"] == datetime(2026, 1, 15, 13, 0, tzinfo=UTC)


def test_time_conversion() -> None:
    """HH:MM strings and time objects map to seconds since midnight."""
    assert time_to_seconds("08:00") == 28800
    assert time_to_seconds("22:30") == 81000
    assert time_to_seconds("00:00") == 0
    assert time_to_seconds(time(6, 30)) == 23400
    with pytest.raises(ValueError):
        time_to_seconds("24:00")
    with pytest.raises(ValueError):
        time_to_seconds("not-a-time")


async def test_build_schedule_payload_keeps_other_days(
    coordinator: OpenMoticsCoordinator,
) -> None:
    """Only the listed days are replaced; other days keep their schedule."""
    from custom_components.renson_smartliving.__init__ import (
        _build_schedule_payload,
    )

    coordinator.thermostats = [
        {
            "id": 0,
            "heating_schedule": {
                "mon": {"0": 14},
                "tue": {"0": 14, "25200": 19},
                "wed": {"0": 15},
            },
        }
    ]
    payload = _build_schedule_payload(
        coordinator,
        0,
        ["tue"],
        [{"time": "08:00", "temperature": 20}],
    )
    schedule = payload["heating_schedule"]
    assert schedule["tue"] == {28800: 20.0}
    assert schedule["mon"] == {"0": 14}
    assert schedule["wed"] == {"0": 15}

    payload_all = _build_schedule_payload(
        coordinator, 0, None, [{"time": "21:00", "temperature": 17}]
    )
    assert all(
        day == {75600: 17.0} for day in payload_all["heating_schedule"].values()
    )


async def test_build_schedule_payload_week(
    coordinator: OpenMoticsCoordinator,
) -> None:
    """A week payload replaces only the listed days."""
    from custom_components.renson_smartliving.__init__ import (
        _build_schedule_payload,
    )

    coordinator.thermostats = [
        {
            "id": 0,
            "heating_schedule": {
                "mon": {"0": 14},
                "tue": {"0": 14, "25200": 19},
                "wed": {"0": 15},
            },
        }
    ]
    payload = _build_schedule_payload(
        coordinator,
        0,
        None,
        None,
        {
            "mon": [{"time": "07:00", "temperature": 20}],
            "tue": [{"time": "07:00", "temperature": 21}],
        },
    )
    schedule = payload["heating_schedule"]
    assert schedule["mon"] == {25200: 20.0}
    assert schedule["tue"] == {25200: 21.0}
    assert schedule["wed"] == {"0": 15}


async def test_update_local_config_refreshes_attributes(
    coordinator: OpenMoticsCoordinator,
) -> None:
    """After a schedule write the attributes reflect the change at once."""
    from custom_components.renson_smartliving.__init__ import (
        _update_local_config,
    )

    _load_status(coordinator)
    climate = _make_climate(coordinator)
    coordinator.thermostats = [
        {
            "id": 0,
            "name": "Living",
            "room": 2,
            "away_heating": 13.0,
            "early_heating": 0,
            "heating_schedule": {"mon": {"0": 14}},
        }
    ]

    _update_local_config(
        coordinator, 0, {"early_heating": 30, "away_heating": 12.0}
    )
    attrs = climate.extra_state_attributes
    assert attrs["lead_time"] == 30
    assert attrs["away_temperature"] == 12.0


async def test_set_temperature_zero_expiration_is_permanent(
    hass: HomeAssistant,
    coordinator: OpenMoticsCoordinator,
) -> None:
    """expiration_hours=0 sends no preset_expiration (permanent override)."""
    _load_status(coordinator)
    climate = _make_climate(coordinator)
    hass.config_entries.async_update_entry(
        coordinator.entry, options={CONF_PRESET_EXPIRATION_HOURS: 0}
    )
    coordinator.client = MagicMock()
    coordinator.client.set_thermostat_control = AsyncMock()

    await climate.async_set_temperature(temperature=22.0)

    payload = coordinator.client.set_thermostat_control.call_args.args[1]
    assert payload == {"setpoint": 22.0}
    assert "preset_expiration" not in payload


async def test_set_schedule_requires_setpoints_or_week() -> None:
    """Calling _async_set_schedule with neither setpoints nor week raises."""
    from custom_components.renson_smartliving.__init__ import _async_set_schedule

    call = MagicMock()
    call.data = {"entity_id": ["climate.living"]}
    call.hass = MagicMock()

    with pytest.raises(ValueError, match="non-empty setpoints list or a week"):
        await _async_set_schedule(call)


async def test_set_schedule_rejects_empty_setpoints() -> None:
    """An empty setpoints list would wipe the schedule: rejected."""
    from custom_components.renson_smartliving.__init__ import _async_set_schedule

    call = MagicMock()
    call.data = {"entity_id": ["climate.living"], "setpoints": [], "days": ["mon"]}
    call.hass = MagicMock()

    with pytest.raises(ValueError, match="non-empty setpoints list or a week"):
        await _async_set_schedule(call)


def test_convert_setpoints_rejects_duplicate_times() -> None:
    """Duplicate times would silently collapse in the gateway format."""
    from custom_components.renson_smartliving.__init__ import _convert_setpoints

    with pytest.raises(ValueError, match="Duplicate setpoint time: 07:00"):
        _convert_setpoints([
            {"time": "07:00", "temperature": 19},
            {"time": "07:00", "temperature": 20},
        ])


async def test_set_config_requires_a_field() -> None:
    """Calling _async_set_config with no config fields raises."""
    from custom_components.renson_smartliving.__init__ import _async_set_config

    call = MagicMock()
    call.data = {"entity_id": ["climate.living"]}
    call.hass = MagicMock()

    with pytest.raises(ValueError, match="away_temperature and/or lead_time"):
        await _async_set_config(call)


async def test_resolve_thermostat_unknown_entity(
    coordinator: OpenMoticsCoordinator,
) -> None:
    """_resolve_thermostat raises for an unknown entity id."""
    from custom_components.renson_smartliving.__init__ import _resolve_thermostat
    from custom_components.renson_smartliving.const import DOMAIN

    coordinator.hass.data.setdefault(DOMAIN, {})["climate_entities"] = {}

    with pytest.raises(ValueError, match="Unknown OpenMotics climate entity"):
        _resolve_thermostat(coordinator.hass, "climate.nonexistent")


def test_seconds_to_time_edges() -> None:
    """seconds_to_time handles midnight and end-of-day."""
    assert seconds_to_time(0) == "00:00"
    assert seconds_to_time(86340) == "23:59"
    assert seconds_to_time(43200) == "12:00"


@pytest.fixture
def ha_utc() -> Iterator[None]:
    """Pin the HA timezone to UTC.

    The test harness runs HA in US/Pacific to surface timezone
    assumptions; the override tests below resolve wall-clock "until"
    times in the HA timezone and assert exact gateway wall-clock
    payloads, so they need a known HA timezone.
    """
    previous = dt_util.DEFAULT_TIME_ZONE
    dt_util.set_default_time_zone(UTC)
    yield
    dt_util.set_default_time_zone(previous)


async def test_apply_override_hours(
    coordinator: OpenMoticsCoordinator,
    freezer: FrozenDateTimeFactory,
    ha_utc: None,
) -> None:
    """apply_override(hours=...) PUTs the setpoint with that expiration."""
    _load_status(coordinator)
    climate = _make_climate(coordinator)
    coordinator.client = MagicMock()
    coordinator.client.set_thermostat_control = AsyncMock()

    # 11:00 UTC + 30min = 11:30 UTC = 12:30 gateway (Brussels)
    freezer.move_to(datetime(2026, 1, 15, 11, 0, tzinfo=UTC))
    await climate.async_apply_override(21.0, hours=0.5)

    thermostat_id, payload = coordinator.client.set_thermostat_control.call_args.args
    assert thermostat_id == 0
    assert payload["setpoint"] == 21.0
    assert payload["preset_expiration"] == "2026-01-15T12:30:00"


async def test_apply_override_until_today(
    coordinator: OpenMoticsCoordinator,
    freezer: FrozenDateTimeFactory,
    ha_utc: None,
) -> None:
    """until later today (HA timezone) expires at that wall-clock time."""
    _load_status(coordinator)
    climate = _make_climate(coordinator)
    coordinator.client = MagicMock()
    coordinator.client.set_thermostat_control = AsyncMock()

    # 23:45 UTC today = 00:45 gateway (Brussels) tomorrow
    freezer.move_to(datetime(2026, 1, 15, 11, 0, tzinfo=UTC))
    await climate.async_apply_override(21.0, until=time(23, 45))

    payload = coordinator.client.set_thermostat_control.call_args.args[1]
    assert payload["preset_expiration"] == "2026-01-16T00:45:00"


async def test_apply_override_until_tomorrow(
    coordinator: OpenMoticsCoordinator,
    freezer: FrozenDateTimeFactory,
    ha_utc: None,
) -> None:
    """until earlier today resolves to tomorrow (next occurrence)."""
    _load_status(coordinator)
    climate = _make_climate(coordinator)
    coordinator.client = MagicMock()
    coordinator.client.set_thermostat_control = AsyncMock()

    # 00:05 UTC is already past 11:00: next occurrence is tomorrow,
    # 00:05 UTC on the 16th = 01:05 gateway (Brussels)
    freezer.move_to(datetime(2026, 1, 15, 11, 0, tzinfo=UTC))
    await climate.async_apply_override(21.0, until=time(0, 5))

    payload = coordinator.client.set_thermostat_control.call_args.args[1]
    assert payload["preset_expiration"] == "2026-01-16T01:05:00"


async def test_apply_override_permanent(
    coordinator: OpenMoticsCoordinator,
) -> None:
    """permanent=True sends no preset_expiration."""
    _load_status(coordinator)
    climate = _make_climate(coordinator)
    coordinator.client = MagicMock()
    coordinator.client.set_thermostat_control = AsyncMock()

    await climate.async_apply_override(21.0, permanent=True)

    payload = coordinator.client.set_thermostat_control.call_args.args[1]
    assert payload == {"setpoint": 21.0}
