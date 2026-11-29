from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock
from zoneinfo import ZoneInfo

import pytest

from custom_components.renson_smartliving.api import OpenMoticsError
from custom_components.renson_smartliving.coordinator import (
    GatewayInfo,
    OpenMoticsCoordinator,
    RoomInfo,
    _expand_truncated_name,
)
from tests.fixtures import PLATFORM_DETAILS, PLATFORM_DETAILS_V2, VERSION, VERSION_REST


async def test_naming_room_equals_name(coordinator: OpenMoticsCoordinator) -> None:
    """When room name == entity name, room is in unique_id but not entity_id."""
    coordinator.rooms = {1: RoomInfo(id=1, name="Kitchen", floor=0)}

    naming = coordinator.resolve_entity_naming("Kitchen", 1, "light", 10, "light")

    assert "kitchen_kitchen" in naming.unique_id
    assert naming.suggested_entity_id == "light.kitchen"


async def test_naming_room_differs_from_name(coordinator: OpenMoticsCoordinator) -> None:
    """When room name != entity name, room appears in both unique_id and entity_id."""
    coordinator.rooms = {1: RoomInfo(id=1, name="Kitchen", floor=0)}

    naming = coordinator.resolve_entity_naming("Ceiling", 1, "light", 11, "light")

    assert "kitchen_ceiling" in naming.unique_id
    assert naming.suggested_entity_id == "light.kitchen_ceiling"


async def test_naming_no_room(coordinator: OpenMoticsCoordinator) -> None:
    """When room_id is None, unique_id and entity_id use just the name."""
    naming = coordinator.resolve_entity_naming("Doorbell", None, "input", 5, "event")

    assert "doorbell" in naming.unique_id
    assert "input_5_doorbell" in naming.unique_id
    assert naming.suggested_entity_id == "event.doorbell"


def test_expand_truncated_name_matches_room() -> None:
    """Truncated name whose first 16 chars match room name is expanded."""
    assert _expand_truncated_name("Slaapkamer Ouder", "Slaapkamer Ouders") == "Slaapkamer Ouders"


def test_expand_truncated_name_no_match() -> None:
    """Name that doesn't match room is returned as-is."""
    assert _expand_truncated_name("Garage", "Slaapkamer Ouders") == "Garage"


def test_expand_truncated_name_long_room() -> None:
    """Longer room name is expanded when first 16 chars match."""
    assert _expand_truncated_name("Very Long Room N", "Very Long Room Name Here") == "Very Long Room Name Here"


def test_expand_truncated_name_short_room() -> None:
    """Room name <= 16 chars is never expanded (no truncation possible)."""
    assert _expand_truncated_name("Garage", "Garage") == "Garage"


def test_expand_truncated_name_no_room() -> None:
    """Empty room name returns the name unchanged."""
    assert _expand_truncated_name("Something", "") == "Something"


async def test_naming_truncated_name_expanded(coordinator: OpenMoticsCoordinator) -> None:
    """Truncated sensor name is expanded to full room name for entity_id and friendly_name."""
    coordinator.rooms = {12: RoomInfo(id=12, name="Slaapkamer Ouders", floor=255)}

    naming = coordinator.resolve_entity_naming(
        "Slaapkamer Ouder", 12, "sensor_temperature", 5, "sensor",
    )

    assert naming.friendly_name == "Slaapkamer Ouders"
    assert naming.suggested_entity_id == "sensor.slaapkamer_ouders"


async def test_naming_entity_id_prefix(coordinator: OpenMoticsCoordinator) -> None:
    """entity_id_prefix is prepended to the entity_id but not the friendly_name."""
    coordinator.rooms = {12: RoomInfo(id=12, name="Slaapkamer Ouders", floor=255)}

    naming = coordinator.resolve_entity_naming(
        "Slaapkamer Ouders", 12, "sensor_temperature", 5, "sensor",
        entity_id_prefix="temp",
    )

    assert naming.friendly_name == "Slaapkamer Ouders"
    assert naming.suggested_entity_id == "sensor.temp_slaapkamer_ouders"


def test_gateway_info_v2_null_master_serial() -> None:
    """V2 gateways send master_serial=None; it should become an empty string."""
    info = GatewayInfo.from_config(PLATFORM_DETAILS_V2, VERSION_REST)
    assert info.master_serial == ""
    assert info.platform == "CLASSIC"
    assert info.model == "CLASSIC"
    assert info.gateway_version == "3.11.1"
    assert info.master_version == "3.143.131"


def test_gateway_info_v3_master_serial() -> None:
    """V3 gateways send a real master_serial string."""
    info = GatewayInfo.from_config(PLATFORM_DETAILS, VERSION)
    assert info.master_serial == "SN123456"
    assert info.model == "BRAIN+"


async def test_handle_connect_fetches_and_tracks_timezone(
    coordinator: OpenMoticsCoordinator,
) -> None:
    """The per-connection-cycle setup fetches the gateway timezone."""
    coordinator.client.get_timezone = AsyncMock(return_value="Europe/Brussels")

    await coordinator.handle_connect()

    assert coordinator._gw_tz == ZoneInfo("Europe/Brussels")


def test_gw_wall_clock_to_utc(coordinator: OpenMoticsCoordinator) -> None:
    """Naive gateway wall-clock timestamps convert to aware UTC datetimes."""
    # 14:00 Brussels = 13:00 UTC
    assert coordinator.gw_wall_clock_to_utc("2026-01-15T14:00:00") == datetime(
        2026, 1, 15, 13, 0, tzinfo=UTC
    )
    # Already-aware values pass through as the same instant.
    assert coordinator.gw_wall_clock_to_utc(
        "2026-01-15T13:00:00+00:00"
    ) == datetime(2026, 1, 15, 13, 0, tzinfo=UTC)
    # Missing and unparseable values convert to None.
    assert coordinator.gw_wall_clock_to_utc(None) is None
    assert coordinator.gw_wall_clock_to_utc("") is None
    assert coordinator.gw_wall_clock_to_utc("not a timestamp") is None


def test_utc_to_gw_wall_clock(coordinator: OpenMoticsCoordinator) -> None:
    """Aware datetimes convert to naive gateway wall-clock strings."""
    # 13:00 UTC = 14:00 Brussels; aware non-UTC converts through the instant.
    assert coordinator.utc_to_gw_wall_clock(
        datetime(2026, 1, 15, 14, 0, tzinfo=ZoneInfo("Europe/Brussels"))
    ) == "2026-01-15T14:00:00"


def test_conversion_without_timezone_raises(
    coordinator: OpenMoticsCoordinator,
) -> None:
    """Converting without a tracked timezone raises instead of silently
    converting with a wrong timezone."""
    coordinator._gw_tz = None

    with pytest.raises(OpenMoticsError):
        coordinator.gw_wall_clock_to_utc("2026-01-15T14:00:00")
    with pytest.raises(OpenMoticsError):
        coordinator.utc_to_gw_wall_clock(datetime(2026, 1, 15, 13, 0, tzinfo=UTC))
