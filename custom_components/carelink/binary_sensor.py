"""Binary sensor platform for CareLink."""

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import BINARY_SENSORS, COORDINATOR, DOMAIN
from .entity import CarelinkEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up CareLink connectivity sensors."""
    coordinator = hass.data[DOMAIN][entry.entry_id][COORDINATOR]
    async_add_entities(
        CarelinkConnectivityEntity(coordinator, description)
        for description in BINARY_SENSORS
    )


class CarelinkConnectivityEntity(CarelinkEntity, BinarySensorEntity):
    """A CareLink connectivity sensor."""

    @property
    def is_on(self) -> bool:
        return self.coordinator.data.get(self.entity_description.key) is True
