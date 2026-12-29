"""Binary sensor platform for CareLink."""

from datetime import datetime, timedelta

from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_RESTORED
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .const import (
    ALERT_SIGNAL,
    CONNECTIVITY_SENSORS,
    COORDINATOR,
    DEFAULT_READING_DELAY_MINUTES,
    DOMAIN,
    PUMP_SUSPENDED_SENSOR,
    READING_DELAY_MINUTES,
    READING_DELAY_SENSOR,
    SENSOR_KEY_LASTSG_TIMESTAMP,
    SENSOR_KEY_UPDATE_TIMESTAMP,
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
        CarelinkStatusEntity(coordinator, description)
        for description in CONNECTIVITY_SENSORS
    ]
    entities.append(
        CarelinkStatusEntity(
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


class CarelinkStatusEntity(CarelinkBooleanEntity):
    """Report only confirmed transitions between consecutive reliable polls."""

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._latest: datetime | None = None
        self._previous: bool | None = None
        self._observe()

    @callback
    def _handle_coordinator_update(self) -> None:
        old = self.hass.states.get(self.entity_id)
        super()._handle_coordinator_update()
        if self._observe() and old and not old.attributes.get(ATTR_RESTORED):
            kind = (
                "suspension"
                if self.entity_description is PUMP_SUSPENDED_SENSOR
                else "connection"
            )
            async_dispatcher_send(
                self.hass, ALERT_SIGNAL.format(kind, self.entity_id), self.is_on
            )

    def _observe(self) -> bool:
        if not self.available:
            self._previous = None
            return False
        # Unknown always breaks a sequence, even on an out-of-order report.
        current = self.is_on
        if current is None:
            self._previous = None
        update = self.coordinator.data[SENSOR_KEY_UPDATE_TIMESTAMP]
        if update > dt_util.utcnow() or (
            self._latest is not None and update < self._latest
        ):
            return False
        # A fresh report advances the clock even when its flag is missing.
        self._latest = update
        previous, self._previous = self._previous, current
        return previous is not None and previous != current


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
