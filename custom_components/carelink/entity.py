"""Shared Home Assistant entity behavior for CareLink."""

import logging

from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryError, ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import DeviceInfo, EntityDescription
from homeassistant.helpers.update_coordinator import (
    CoordinatorEntity,
    DataUpdateCoordinator,
)
from homeassistant.util import dt as dt_util

from .const import (
    CONNECTIVITY_SENSORS,
    DATA_STALE_AFTER,
    DEVICE_PUMP_MODEL,
    DEVICE_PUMP_NAME,
    DEVICE_PUMP_SERIAL,
    DOMAIN,
    PUMP_SUSPENDED_SENSOR,
    READING_DELAY_SENSOR,
    SENSOR_KEY_UPDATE_TIMESTAMP,
    SENSORS,
    SENSORS_AVAILABLE_WHEN_STALE,
    STATUS_SENSORS,
    TEMP_TARGET_SENSOR,
)

_LOGGER = logging.getLogger(__name__)

_LEGACY_KEYS = {(Platform.SENSOR, description.key) for description in SENSORS} | {
    (Platform.BINARY_SENSOR, description.key) for description in CONNECTIVITY_SENSORS
}
_PUMP_KEYS = _LEGACY_KEYS | {
    (Platform.BINARY_SENSOR, description.key)
    for description in (PUMP_SUSPENDED_SENSOR, READING_DELAY_SENSOR, TEMP_TARGET_SENSOR)
}
_ALL_KEYS = _PUMP_KEYS | {(Platform.SENSOR, item.key) for item in STATUS_SENSORS}


def _unique_id(entry_id: str, key: str) -> str:
    return f"{DOMAIN}_{entry_id}_{key}"


def _owns_device(device: dr.DeviceEntry, entry_id: str) -> bool:
    """Older Core versions can associate one device with multiple entries."""
    if hasattr(device, "config_entry_id"):
        return device.config_entry_id == entry_id
    return device.config_entries == {entry_id}


@callback
def async_migrate_entity_ids(coordinator: DataUpdateCoordinator) -> None:
    """Scope known global IDs in place before either platform registers entities."""
    hass = coordinator.hass
    entry_id = coordinator.config_entry.entry_id
    serial = coordinator.data[DEVICE_PUMP_SERIAL]
    registry = er.async_get(hass)
    devices = {
        device.id: device.identifiers
        for device in dr.async_entries_for_config_entry(dr.async_get(hass), entry_id)
        if _owns_device(device, entry_id)
        and any(
            domain == DOMAIN and isinstance(value, str) and value.strip()
            for domain, value in device.identifiers
        )
    }
    previous = set()
    changes = {}
    ambiguous = False
    for platform, key in _ALL_KEYS:
        unique_id = _unique_id(coordinator.scope, key)
        target = registry.async_get_entity_id(platform, DOMAIN, unique_id)
        # HA can transfer an inactive registry row when adding an entity.
        # Check all destinations before changing any rows.
        if target:
            destination = registry.async_get(target)
            if destination.config_entry_id != entry_id or (
                destination.device_id and destination.device_id not in devices
            ):
                raise ConfigEntryError(
                    "Conflicting CareLink entity ownership. Check the registry before reloading."
                )

            if destination.device_id:
                previous.add(destination.device_id)

        if coordinator.number != "1" or (platform, key) not in _LEGACY_KEYS:
            continue
        legacy = registry.async_get_entity_id(platform, DOMAIN, f"{DOMAIN}_{key}")
        if not legacy:
            continue
        row = registry.async_get(legacy)
        if row.config_entry_id and row.config_entry_id != entry_id:
            continue
        if not row.config_entry_id or target or row.device_id not in devices:
            ambiguous = True
            continue
        if not isinstance(serial, str) or not serial.strip():
            # A partial response must not strand every existing entity.
            raise ConfigEntryNotReady(
                "Waiting for the CareLink device before upgrading entities"
            )
        if (DOMAIN, serial) not in devices[row.device_id]:
            ambiguous = True
            continue
        changes[legacy] = unique_id
        previous.add(row.device_id)

    # The phone serial can be absent, shared or change on the next poll.
    # Retain an established device and give new devices an entry-specific ID.
    if len(previous) > 1:
        raise ConfigEntryError("Conflicting CareLink device ownership")
    if previous:
        device = dr.async_get(hass).async_get(previous.pop())
        if (
            coordinator.number != "1"
            and (DOMAIN, coordinator.scope) not in device.identifiers
        ):
            raise ConfigEntryError("Conflicting CareLink device ownership")
        coordinator.device_identifiers = device.identifiers
        if not coordinator.last_update_success:
            coordinator.data[DEVICE_PUMP_NAME] = device.name
            coordinator.data[DEVICE_PUMP_MODEL] = device.model
    else:
        coordinator.device_identifiers = {(DOMAIN, coordinator.scope)}

    if ambiguous:
        _LOGGER.warning(
            "Some legacy CareLink entities could not be matched safely. Check your devices and automations."
        )
    for entity_id, unique_id in changes.items():
        registry.async_update_entity(entity_id, new_unique_id=unique_id)


@callback
def async_update_device_model(
    coordinator: DataUpdateCoordinator, model: str | None
) -> None:
    """Home Assistant reads device_info at setup. Follow later pump changes in place."""
    if (
        not coordinator.device_identifiers
        or coordinator.data[DEVICE_PUMP_MODEL] == model
    ):
        return
    registry = dr.async_get(coordinator.hass)
    entry_id = coordinator.config_entry.entry_id
    for device in dr.async_entries_for_config_entry(registry, entry_id):
        if device.identifiers == coordinator.device_identifiers and _owns_device(
            device, entry_id
        ):
            registry.async_update_device(device.id, model=model)
            return


@callback
def async_remove_person(hass: HomeAssistant, entry_id: str, scope: str) -> None:
    """Remove only known rows after unloading, including disabled entities."""
    registry = er.async_get(hass)
    devices = dr.async_get(hass)
    owned = {d.id for d in dr.async_entries_for_config_entry(devices, entry_id)}
    removed = set()
    for platform, key in _ALL_KEYS:
        target = registry.async_get_entity_id(platform, DOMAIN, _unique_id(scope, key))
        if not target:
            continue
        row = registry.async_get(target)
        if row.config_entry_id != entry_id:
            continue
        if row.device_id in owned:
            removed.add(row.device_id)
        registry.async_remove(target)
    for device_id in removed:
        if not er.async_entries_for_device(
            registry, device_id, include_disabled_entities=True
        ):
            devices.async_remove_device(device_id)


class CarelinkEntity(CoordinatorEntity):
    """Associate a CareLink reading with its pump and coordinator."""

    def __init__(
        self,
        coordinator: DataUpdateCoordinator,
        description: EntityDescription,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._attr_unique_id = _unique_id(coordinator.scope, description.key)

    @property
    def device_info(self) -> DeviceInfo:
        """Return the pump described by the latest coordinator data."""
        data = self.coordinator.data
        return DeviceInfo(
            identifiers=self.coordinator.device_identifiers,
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
