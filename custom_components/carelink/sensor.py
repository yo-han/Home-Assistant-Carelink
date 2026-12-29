"""Sensor platform for CareLink."""

from datetime import datetime, timedelta
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.typing import StateType
from homeassistant.helpers.update_coordinator import CoordinatorEntity
from homeassistant.util import dt as dt_util

from . import CarelinkCoordinator
from .const import (
    ALERT_SIGNAL,
    COORDINATOR,
    DATA_STALE_AFTER,
    DOMAIN,
    NOTIFICATION_ACTIVE,
    PERCENT,
    SENSOR_KEY_ACTIVE_NOTIFICATION,
    SENSOR_KEY_CONDUIT_BATTERY_LEVEL,
    SENSOR_KEY_LAST_ALARM,
    SENSOR_KEY_LAST_ALARM_ATTRS,
    SENSOR_KEY_SENSOR_BATTERY_LEVEL,
    SENSOR_KEY_UPDATE_TIMESTAMP,
    SENSORS,
    STATUS_SENSORS,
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
    entities = []
    for description in SENSORS:
        if description.key == SENSOR_KEY_ACTIVE_NOTIFICATION:
            entity_type = CarelinkNotificationEntity
        elif description.key in _OPTIONAL_BATTERIES:
            entity_type = CarelinkBatteryEntity
        else:
            entity_type = CarelinkSensorEntity
        entities.append(entity_type(coordinator, description))
    entities.extend(
        CarelinkStatusEntity(coordinator, entry.entry_id, description)
        for description in STATUS_SENSORS
    )
    async_add_entities(entities)


class CarelinkStatusEntity(CoordinatorEntity[CarelinkCoordinator], SensorEntity):
    """Entry diagnostics are independent of pump identity and reading freshness."""

    def __init__(
        self,
        coordinator: CarelinkCoordinator,
        entry_id: str,
        description: SensorEntityDescription,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = f"{DOMAIN}_{entry_id}_{description.key}"

    @property
    def available(self) -> bool:
        """A failed refresh is itself a reportable state."""
        return True

    @property
    def native_value(self) -> str:
        """Return a technical outcome without any CareLink payload fields."""
        if self.entity_description.key == "refresh_status":
            return self.coordinator.refresh_status
        return self.coordinator.nightscout_status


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


class CarelinkNotificationEntity(CarelinkSensorEntity):
    """Keep the last observed alarm across clears and temporary outages."""

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._last_update: datetime | None = None
        self._last_alarm: datetime | None = None
        self._alarm_guids: set[str] = set()
        # The first snapshot on startup or reload is a baseline.
        self._new_notification()

    @callback
    def _handle_coordinator_update(self) -> None:
        super()._handle_coordinator_update()
        if self.available and self._new_notification():
            # Only the selected sensor's trigger listens. No alarm data is sent.
            async_dispatcher_send(
                self.hass, ALERT_SIGNAL.format("notification", self.entity_id)
            )

    def _new_notification(self) -> bool:
        data = self.coordinator.data
        update = data.get(SENSOR_KEY_UPDATE_TIMESTAMP)
        now = dt_util.utcnow()
        if update is None or not timedelta(0) <= now - update < DATA_STALE_AFTER:
            return False
        if self._last_update is not None and update < self._last_update:
            return False

        initial = self._last_update is None
        self._last_update = update
        timestamp = data.get(SENSOR_KEY_LAST_ALARM)
        guid = data.get(SENSOR_KEY_LAST_ALARM_ATTRS, {}).get("GUID")
        if (
            data.get(NOTIFICATION_ACTIVE) is None
            or timestamp is None
            or not timedelta(0) <= now - timestamp < DATA_STALE_AFTER
            or not isinstance(guid, str)
            or not guid.strip()
            or (self._last_alarm is not None and timestamp < self._last_alarm)
        ):
            return False

        # Retain only the newest timestamp. Several occurrences can share it.
        seen = guid in self._alarm_guids
        if self._last_alarm != timestamp:
            self._last_alarm = timestamp
            self._alarm_guids.clear()
        # A cleared occurrence must not fire if it reappears in an older history.
        self._alarm_guids.add(guid)
        return not initial and not seen and data[NOTIFICATION_ACTIVE]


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
