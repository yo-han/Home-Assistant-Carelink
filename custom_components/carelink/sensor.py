"""Sensor platform for CareLink."""

from datetime import datetime, timedelta
from hashlib import blake2s
from typing import Any

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.dispatcher import async_dispatcher_send
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.typing import StateType
from homeassistant.util import dt as dt_util

from . import CarelinkCoordinator, coordinators
from .capabilities import BATTERIES, FEATURE_SUPPORT, SENSOR_ONLY
from .const import (
    ALERT_SIGNAL,
    DATA_STALE_AFTER,
    NOTIFICATION_ACTIVE,
    PEOPLE,
    PERCENT,
    SENSOR_KEY_ACTIVE_NOTIFICATION,
    SENSOR_KEY_LAST_ALARM,
    SENSOR_KEY_LAST_ALARM_ATTRS,
    SENSOR_KEY_LASTSG_MGDL,
    SENSOR_KEY_LASTSG_MMOL,
    SENSOR_KEY_LASTSG_TIMESTAMP,
    SENSOR_KEY_LASTSG_TREND,
    SENSOR_KEY_PUMP_BATTERY_LEVEL,
    SENSOR_KEY_UPDATE_TIMESTAMP,
    SENSORS,
    STATUS_SENSORS,
)
from .entity import CarelinkEntity

# SugarTV finds the trend and reading time by replacing these ID suffixes.
_GLUCOSE_SUFFIXES = {
    SENSOR_KEY_LASTSG_MGDL: "last_glucose_level_mg_dl",
    SENSOR_KEY_LASTSG_MMOL: "last_glucose_level_mmol",
    SENSOR_KEY_LASTSG_TIMESTAMP: "last_glucose_update",
    SENSOR_KEY_LASTSG_TREND: "last_glucose_trend",
}

_TREND_ICONS = {
    "NONE": "mdi:arrow-right",
    "FLAT": "mdi:arrow-right",
    "UP": "mdi:arrow-up",
    "UP_DOUBLE": "mdi:chevron-double-up",
    "UP_TRIPLE": "mdi:chevron-triple-up",
    "DOWN": "mdi:arrow-down",
    "DOWN_DOUBLE": "mdi:chevron-double-down",
    "DOWN_TRIPLE": "mdi:chevron-triple-down",
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up CareLink sensors."""
    for coordinator in coordinators(hass, entry):
        async_add_entities(_entities(coordinator))


def _entities(coordinator: CarelinkCoordinator) -> list[SensorEntity]:
    entities = []
    for description in SENSORS:
        if description.key == SENSOR_KEY_ACTIVE_NOTIFICATION:
            entity_type = CarelinkNotificationEntity
        elif description.key == SENSOR_KEY_LASTSG_TREND:
            entity_type = CarelinkTrendEntity
        elif description.key in BATTERIES:
            entity_type = CarelinkBatteryEntity
        else:
            entity_type = CarelinkSensorEntity
        entities.append(entity_type(coordinator, description))
    entities.extend(
        CarelinkStatusEntity(coordinator, description) for description in STATUS_SENSORS
    )
    return entities


class CarelinkStatusEntity(CarelinkEntity, SensorEntity):
    """Entry diagnostics are independent of pump identity and reading freshness."""

    @property
    def device_info(self):
        """Keep existing single-person diagnostics independent of the pump."""
        if PEOPLE in self.coordinator.config_entry.data:
            return super().device_info
        return None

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

    _unrecorded_attributes = frozenset({FEATURE_SUPPORT})

    @property
    def suggested_object_id(self) -> str | None:
        """Keep new glucose IDs paired across languages and duplicate device names."""
        if suffix := _GLUCOSE_SUFFIXES.get(self.entity_description.key):
            # A trailing _2 from HA would break the card's suffix match.
            scope = self.coordinator.scope
            group = blake2s(scope.encode(), digest_size=5).hexdigest()
            return f"{group}_{suffix}"
        return super().suggested_object_id

    @property
    def native_value(self) -> StateType | datetime:
        return self.coordinator.data.get(self.entity_description.key)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        return self.coordinator.data.get(
            f"{self.entity_description.key}_attributes", {}
        )


class CarelinkTrendEntity(CarelinkSensorEntity):
    """Show CareLink's reported direction without changing its raw state."""

    @property
    def icon(self) -> str | None:
        """Keep the registry default neutral when HA restores an unavailable entity."""
        trend = self.native_value
        if (
            self.registry_entry is None
            or not self.available
            or not isinstance(trend, str)
        ):
            return super().icon
        return _TREND_ICONS.get(trend.strip().upper(), super().icon)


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
        if self.entity_description.key == SENSOR_KEY_PUMP_BATTERY_LEVEL:
            return (
                None
                if self.coordinator.data.get(SENSOR_ONLY)
                else SensorDeviceClass.BATTERY
            )
        if self.entity_description.key in self.coordinator.data:
            return SensorDeviceClass.BATTERY
        return None

    @property
    def native_unit_of_measurement(self) -> str | None:
        return PERCENT if self.device_class else None

    @property
    def state_class(self) -> SensorStateClass | None:
        return SensorStateClass.MEASUREMENT if self.device_class else None
