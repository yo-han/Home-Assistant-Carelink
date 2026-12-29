"""Sensor platform for CareLink."""

from datetime import datetime
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.typing import StateType

from .const import (
    COORDINATOR,
    DOMAIN,
    PERCENT,
    SENSOR_KEY_CONDUIT_BATTERY_LEVEL,
    SENSOR_KEY_SENSOR_BATTERY_LEVEL,
    SENSORS,
)
from .entity import CarelinkEntity

_OPTIONAL_BATTERIES = (
    SENSOR_KEY_CONDUIT_BATTERY_LEVEL,
    SENSOR_KEY_SENSOR_BATTERY_LEVEL,
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up CareLink sensors."""
    coordinator = hass.data[DOMAIN][entry.entry_id][COORDINATOR]
    async_add_entities(
        CarelinkBatteryEntity(coordinator, description)
        if description.key in _OPTIONAL_BATTERIES
        else CarelinkSensorEntity(coordinator, description)
        for description in SENSORS
    )


class CarelinkSensorEntity(CarelinkEntity, SensorEntity):
    """A CareLink sensor with optional reading details."""

    @property
    def native_value(self) -> StateType | datetime:
        return self.coordinator.data.get(self.entity_description.key)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return self.coordinator.data.get(
            f"{self.entity_description.key}_attributes", {}
        )


class CarelinkBatteryEntity(CarelinkSensorEntity):
    """Follow the current device's capabilities, including transmitter changes."""

    @property
    def device_class(self) -> SensorDeviceClass | None:
        if self.entity_description.key in self.coordinator.data:
            return SensorDeviceClass.BATTERY
        return None

    @property
    def native_unit_of_measurement(self) -> str | None:
        return PERCENT if self.device_class else None

    @property
    def state_class(self) -> SensorStateClass | None:
        return SensorStateClass.MEASUREMENT if self.device_class else None
