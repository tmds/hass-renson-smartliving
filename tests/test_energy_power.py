from __future__ import annotations

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import UpdateFailed
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.renson_smartliving.api import OpenMoticsError
from custom_components.renson_smartliving.coordinator import OpenMoticsCoordinator
from custom_components.renson_smartliving.energy_power import (
    EnergyPowerCoordinator,
    create_energy_power_entities,
)


async def test_energy_module_power_keeps_channel_identity_when_data_is_missing(
    hass: HomeAssistant,
    coordinator: OpenMoticsCoordinator,
    mock_config_entry: MockConfigEntry,
) -> None:
    power = EnergyPowerCoordinator(hass, coordinator, mock_config_entry)
    entities = create_energy_power_entities(
        coordinator,
        power,
        [
            {"id": 6, "input0": "Load", "input1": ""},
            {"id": 8, "input0": "Not in use", "input1": "Load", "input2": "Solar"},
        ],
    )
    by_channel = {entity.unique_id: entity for entity in entities}
    first = by_channel["aabbccddeeff_energy_power_6_0"]
    second = by_channel["aabbccddeeff_energy_power_8_1"]
    third = by_channel["aabbccddeeff_energy_power_8_2"]
    assert set(by_channel) == {first.unique_id, second.unique_id, third.unique_id}

    power.data = {"8": [[230, 50, 1, 200], [230, 50, 0, 0], [230, 50, 1, -75]]}
    coordinator.connected = True
    assert first.native_value is None
    assert not first.available
    assert second.native_value == 0
    assert second.available
    assert third.native_value == -75

    power.data = {"6": [[230, 50, 1, 180]], "8": [None, [230], [230, 50, 1, None]]}
    assert first.native_value == 180
    assert not second.available
    assert not third.available


async def test_energy_module_poll_failure_is_separate_from_websocket_availability(
    hass: HomeAssistant,
    coordinator: OpenMoticsCoordinator,
    mock_config_entry: MockConfigEntry,
) -> None:
    power = EnergyPowerCoordinator(hass, coordinator, mock_config_entry)
    coordinator.connected = True
    coordinator.client.get_realtime_power.side_effect = OpenMoticsError("unavailable")
    with pytest.raises(UpdateFailed, match="Cannot read energy module power"):
        await power._async_update_data()
    assert coordinator.connected
