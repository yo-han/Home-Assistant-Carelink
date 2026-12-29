"""Sensor platform for CareLink."""

from datetime import datetime
from typing import Any

from homeassistant.components.sensor import SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.typing import StateType

from .const import COORDINATOR, DOMAIN, SENSORS
from .entity import CarelinkEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up CareLink sensors."""
    coordinator = hass.data[DOMAIN][entry.entry_id][COORDINATOR]
    async_add_entities(
        CarelinkSensorEntity(coordinator, description) for description in SENSORS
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
