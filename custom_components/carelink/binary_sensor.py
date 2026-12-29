"""Binary sensor platform for CareLink."""

from datetime import timedelta

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .const import (
    CONNECTIVITY_SENSORS,
    COORDINATOR,
    DEFAULT_READING_DELAY_MINUTES,
    DOMAIN,
    PUMP_SUSPENDED_SENSOR,
    READING_DELAY_MINUTES,
    READING_DELAY_SENSOR,
    SENSOR_KEY_LASTSG_TIMESTAMP,
    TEMP_TARGET_REMAINING,
    TEMP_TARGET_SENSOR,
)
from .entity import CarelinkEntity


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up binary sensors for this entry."""
    coordinator = hass.data[DOMAIN][entry.entry_id][COORDINATOR]
    entities = [
        CarelinkBooleanEntity(coordinator, description)
        for description in CONNECTIVITY_SENSORS
    ]
    entities.append(
        CarelinkBooleanEntity(
            coordinator,
            PUMP_SUSPENDED_SENSOR,
            unique_id=f"{DOMAIN}_{entry.entry_id}_{PUMP_SUSPENDED_SENSOR.key}",
        )
    )
    entities.append(
        CarelinkTempTargetEntity(
            coordinator,
            TEMP_TARGET_SENSOR,
            unique_id=f"{DOMAIN}_{entry.entry_id}_{TEMP_TARGET_SENSOR.key}",
        )
    )
    async_add_entities([*entities, CarelinkReadingDelayEntity(coordinator, entry)])


class CarelinkBooleanEntity(CarelinkEntity, BinarySensorEntity):
    """A status flag reported directly by CareLink."""

    @property
    def is_on(self) -> bool | None:
        """Only explicit booleans confirm the state."""
        value = self.coordinator.data.get(self.entity_description.key)
        return value if isinstance(value, bool) else None


class CarelinkTempTargetEntity(CarelinkBooleanEntity):
    """Report exercise mode and the estimated remaining minutes."""

    @property
    def extra_state_attributes(self) -> dict[str, int]:
        minutes = self.coordinator.data.get(TEMP_TARGET_REMAINING)
        return {"time_remaining": minutes} if minutes is not None else {}


class CarelinkReadingDelayEntity(CarelinkEntity, BinarySensorEntity):
    """Report the age of the latest glucose reading independently of the connection."""

    def __init__(self, coordinator: DataUpdateCoordinator, entry: ConfigEntry) -> None:
        super().__init__(
            coordinator,
            READING_DELAY_SENSOR,
            unique_id=f"{DOMAIN}_{entry.entry_id}_{READING_DELAY_SENSOR.key}",
        )
        self._delay = timedelta(
            minutes=entry.data.get(READING_DELAY_MINUTES, DEFAULT_READING_DELAY_MINUTES)
        )

    @property
    def is_on(self) -> bool | None:
        """Evaluate the same timestamp again on each successful poll."""
        reading = self.coordinator.data.get(SENSOR_KEY_LASTSG_TIMESTAMP)
        if reading is None:
            return None

        # CareLink supplies local wall time without a reliable DST offset.
        if reading.replace(fold=0).utcoffset() != reading.replace(fold=1).utcoffset():
            return None
        age = dt_util.utcnow() - reading
        if age < timedelta(0):
            return None
        return age >= self._delay
