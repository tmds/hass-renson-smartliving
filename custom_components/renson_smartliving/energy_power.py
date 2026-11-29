"""Power readings from the gateway's dedicated energy modules."""

from __future__ import annotations

import asyncio
import logging
import math
from datetime import timedelta
from typing import Any

import aiohttp
from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfPower
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import slugify

from .api import OpenMoticsError
from .coordinator import EntityNaming, OpenMoticsCoordinator
from .entity import OpenMoticsEntity

_LOGGER = logging.getLogger(__name__)
ENERGY_REQUEST_TIMEOUT = 8
ENERGY_UPDATE_INTERVAL = timedelta(seconds=30)


class EnergyPowerCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Poll energy-module readings independently of WebSocket entities."""

    def __init__(
        self,
        hass: HomeAssistant,
        coordinator: OpenMoticsCoordinator,
        entry: ConfigEntry,
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name="OpenMotics energy module power",
            update_interval=ENERGY_UPDATE_INTERVAL,
            always_update=False,
        )
        self._client = coordinator.client

    async def _async_update_data(self) -> dict[str, Any]:
        try:
            async with asyncio.timeout(ENERGY_REQUEST_TIMEOUT):
                return await self._client.get_realtime_power()
        except (aiohttp.ClientError, OpenMoticsError, TimeoutError) as exc:
            raise UpdateFailed("Cannot read energy module power") from exc

    def power(self, module_id: str, channel: int) -> float | None:
        channels = (self.data or {}).get(module_id)
        if not isinstance(channels, list) or channel >= len(channels):
            return None
        reading = channels[channel]
        # The legacy API returns [voltage, frequency, current, power].
        if not isinstance(reading, list) or len(reading) < 4:
            return None
        watts = reading[3]
        if type(watts) not in (int, float) or not math.isfinite(watts):
            return None
        return watts


def energy_power_unique_id_prefix(coordinator: OpenMoticsCoordinator) -> str:
    return f"{coordinator.gateway_info.device_id}_energy_power_"


def create_energy_power_entities(
    coordinator: OpenMoticsCoordinator,
    power: EnergyPowerCoordinator,
    modules: list[dict[str, Any]],
) -> list[OpenMoticsEnergyPowerSensor]:
    """Create one sensor per named module input, even if its reading is missing."""
    entities: list[OpenMoticsEnergyPowerSensor] = []
    prefix = energy_power_unique_id_prefix(coordinator)
    for module in modules:
        if (module_id := module.get("id")) is None:
            continue
        for key, value in module.items():
            if not key.startswith("input") or not key[5:].isdecimal():
                continue
            if not isinstance(value, str) or not (name := value.strip()):
                continue
            if name.casefold() == "not in use":
                continue
            channel = int(key[5:])
            naming = EntityNaming(
                unique_id=f"{prefix}{module_id}_{channel}",
                friendly_name=f"{name} (Energy module)",
                hass_platform="sensor",
                object_id=f"energy_module_power_{slugify(name)}",
            )
            entities.append(
                OpenMoticsEnergyPowerSensor(
                    coordinator, naming, power, str(module_id), channel
                )
            )
    return entities


class OpenMoticsEnergyPowerSensor(OpenMoticsEntity, SensorEntity):
    """Measured real power in watts from one energy-module channel."""

    _attr_device_class = SensorDeviceClass.POWER
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(
        self,
        coordinator: OpenMoticsCoordinator,
        naming: EntityNaming,
        power: EnergyPowerCoordinator,
        module_id: str,
        channel: int,
    ) -> None:
        super().__init__(coordinator, naming)
        self._power = power
        self._module_id = module_id
        self._channel = channel

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self.async_on_remove(self._power.async_add_listener(self.async_write_ha_state))

    @property
    def available(self) -> bool:
        return (
            super().available
            and self._power.last_update_success
            and self.native_value is not None
        )

    @property
    def native_value(self) -> float | None:
        return self._power.power(self._module_id, self._channel)
