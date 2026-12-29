"""Shared Home Assistant entity behavior for CareLink."""

from homeassistant.helpers.entity import DeviceInfo, EntityDescription
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
    DataUpdateCoordinator,
)
from homeassistant.util import dt as dt_util

from .const import (
    DATA_STALE_AFTER,
    DEVICE_PUMP_MODEL,
    DEVICE_PUMP_NAME,
    DEVICE_PUMP_SERIAL,
    DOMAIN,
    INTEGRATION_NAME,
    SENSOR_KEY_UPDATE_TIMESTAMP,
    SENSORS_AVAILABLE_WHEN_STALE,
)


class CarelinkEntity(CoordinatorEntity):
    """Associate a CareLink reading with its pump and coordinator."""

    def __init__(
        self,
        coordinator: DataUpdateCoordinator,
        description: EntityDescription,
        *,
        unique_id: str | None = None,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = unique_id or f"{DOMAIN}_{description.key}"
        if description.has_entity_name:
            return  # Home Assistant combines the device and translated entity names.
        device_name = coordinator.data.get(DEVICE_PUMP_NAME)
        prefix = (
            f"{INTEGRATION_NAME} {device_name}" if device_name else INTEGRATION_NAME
        )
        self._attr_name = f"{prefix} {description.name}"

    @property
    def device_info(self) -> DeviceInfo:
        """Return the pump described by the latest coordinator data."""
        data = self.coordinator.data
        return DeviceInfo(
            identifiers={(DOMAIN, data[DEVICE_PUMP_SERIAL])},
            name=data[DEVICE_PUMP_NAME],
            manufacturer="Medtronic",
            model=data[DEVICE_PUMP_MODEL],
        )

    @property
    def available(self) -> bool:
        """Keep timestamps and status indicators visible when pump data is stale."""
        if not super().available:
            return False
        if self.entity_description.key in SENSORS_AVAILABLE_WHEN_STALE:
            return True
        last_update = self.coordinator.data.get(SENSOR_KEY_UPDATE_TIMESTAMP)
        return (
            last_update is not None
            and dt_util.utcnow() - last_update < DATA_STALE_AFTER
        )
