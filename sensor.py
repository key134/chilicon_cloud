"""Chilicon Cloud production sensors."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME, UnitOfEnergy, UnitOfPower
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.aiohttp_client import async_create_clientsession
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import CONF_INSTALLATION_HASH, DOMAIN
from .coordinator import ChiliconCloud, ChiliconCoordinator

# The coordinator serializes cloud I/O for all entities.
PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    """Register production sensors and discover inverters as data arrives."""
    installation_digest = entry.unique_id
    assert installation_digest is not None
    settings = hass.data[DOMAIN][installation_digest]
    installation_hash = settings[CONF_INSTALLATION_HASH]
    coordinator = ChiliconCoordinator(
        hass,
        ChiliconCloud(
            async_create_clientsession(hass),
            settings[CONF_USERNAME],
            settings[CONF_PASSWORD],
            installation_hash,
        ),
        entry,
    )
    # Add the entities even when the initial poll fails so polling can recover.
    await coordinator.async_refresh()
    async_add_entities(
        [
            ChiliconDailySensor(coordinator, installation_digest),
            ChiliconPowerSensor(coordinator, installation_digest),
            ChiliconLifetimeSensor(coordinator, installation_digest),
        ]
    )

    discovered: set[int] = set()
    count_added = False

    @callback
    def discover() -> None:
        nonlocal count_added
        data = coordinator.data
        if not coordinator.last_update_success or data is None or not data.installer:
            return
        entities: list[SensorEntity] = []
        if not count_added:
            entities.append(ReportingSensor(coordinator, installation_digest))
            count_added = True
        for inverter in data.inverters or {}:
            if inverter in discovered:
                continue
            discovered.add(inverter)
            for cls in (InverterPowerSensor, InverterLastSeenSensor):
                entities.append(cls(coordinator, installation_digest, inverter))
        if entities:
            async_add_entities(entities)

    entry.async_on_unload(coordinator.async_add_listener(discover))
    discover()


class ChiliconSensor(CoordinatorEntity[ChiliconCoordinator], SensorEntity):
    """Represent one field of the shared production snapshot."""

    _field: str

    def __init__(
        self, coordinator: ChiliconCoordinator, installation_digest: str
    ) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{installation_digest}_{self._field}"

    @property
    def native_value(self) -> float | None:
        """Return the latest value when the coordinator has a successful poll."""
        if self.available and self.coordinator.data is not None:
            return getattr(self.coordinator.data, self._field)
        return None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Report the last successful cloud poll time."""
        if self.coordinator.data is None:
            return None
        return {"last_successful_poll": self.coordinator.data.polled_at.isoformat()}


class ChiliconDailySensor(ChiliconSensor):
    """Report the production accumulated on the requested local date."""

    _field = "daily_energy"
    _attr_name = "Chilicon Solar Energy Daily Generated"
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_state_class = SensorStateClass.TOTAL_INCREASING


class ChiliconPowerSensor(ChiliconSensor):
    """Report the instantaneous solar power in watts."""

    _field = "power"
    _attr_name = "Chilicon Solar Power"
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT


class ChiliconLifetimeSensor(ChiliconSensor):
    """Expose the raw reported lifetime energy for optional inspection."""

    _field = "lifetime_energy"
    _attr_name = "Chilicon Solar Lifetime Energy"
    _attr_native_unit_of_measurement = UnitOfEnergy.KILO_WATT_HOUR
    _attr_device_class = SensorDeviceClass.ENERGY
    _attr_entity_registry_enabled_default = False


class ReportingSensor(ChiliconSensor):
    """Count inverters with a recent sample, even if output is zero."""

    _field = "reporting"
    _attr_name = "Chilicon Reporting Inverters"
    _attr_state_class = SensorStateClass.MEASUREMENT

    @property
    def available(self) -> bool:
        data = self.coordinator.data
        return super().available and data is not None and data.inverters is not None


class InverterSensor(CoordinatorEntity[ChiliconCoordinator], SensorEntity):
    """An optional sensor on a single installation-scoped device."""

    _attr_has_entity_name = True
    _attr_entity_registry_enabled_default = False
    _field: str

    def __init__(self, coordinator: ChiliconCoordinator, digest: str, inverter: int):
        super().__init__(coordinator)
        self._inverter = inverter
        identifier = f"{digest}_inverter_{inverter}"
        self._attr_unique_id = f"{identifier}_{self._field}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, identifier)},
            name=f"Chilicon Inverter {inverter & 0xFFFFFFFF:08X}",
            manufacturer="Chilicon Power",
        )

    @property
    def native_value(self) -> float | datetime | None:
        data = self.coordinator.data
        if data and data.inverters and (row := data.inverters.get(self._inverter)):
            return getattr(row, self._field)
        return None

    @property
    def available(self) -> bool:
        return super().available and self.native_value is not None


class InverterPowerSensor(InverterSensor):
    """Latest fresh output for one inverter."""

    _field = "power"
    _attr_name = "Power"
    _attr_native_unit_of_measurement = UnitOfPower.WATT
    _attr_device_class = SensorDeviceClass.POWER
    _attr_state_class = SensorStateClass.MEASUREMENT


class InverterLastSeenSensor(InverterSensor):
    """Time of the latest sample in today's history."""

    _field = "last_seen"
    _attr_name = "Last communication"
    _attr_device_class = SensorDeviceClass.TIMESTAMP
