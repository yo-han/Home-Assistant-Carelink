"""Verify CareLink's Home Assistant entity contracts with synthetic pump data."""

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.components.sensor import SensorEntity
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.util import dt as dt_util

from custom_components.carelink import binary_sensor, sensor
from custom_components.carelink.const import (
    BINARY_SENSORS,
    COORDINATOR,
    DEVICE_PUMP_MODEL,
    DEVICE_PUMP_NAME,
    DEVICE_PUMP_SERIAL,
    DOMAIN,
    SENSORS,
)


@pytest.fixture
def coordinator():
    """Provide the coordinator state read by both platforms."""
    return SimpleNamespace(
        last_update_success=True,
        data={
            DEVICE_PUMP_NAME: "Pump 1",
            DEVICE_PUMP_MODEL: "Test model",
            DEVICE_PUMP_SERIAL: "TEST123",
        },
    )


async def setup_entities(coordinator):
    """Collect entities through Home Assistant's platform entry points."""
    entry = SimpleNamespace(entry_id="test")
    hass = SimpleNamespace(data={DOMAIN: {entry.entry_id: {COORDINATOR: coordinator}}})
    entities = []
    for platform in (sensor, binary_sensor):
        await platform.async_setup_entry(hass, entry, entities.extend)
    by_id = {entity.unique_id: entity for entity in entities}
    assert len(by_id) == len(entities) == 43
    return by_id


@pytest.mark.parametrize("device_name", ["Pump 1", None])
async def test_platform_metadata(coordinator, device_name):
    """Both platforms preserve the existing registry IDs and display names."""
    coordinator.data[DEVICE_PUMP_NAME] = device_name
    entities = await setup_entities(coordinator)
    prefix = "Carelink Pump 1" if device_name else "Carelink"
    expected_device = DeviceInfo(
        identifiers={("carelink", "TEST123")},
        manufacturer="Medtronic",
        model="Test model",
        name=device_name,
    )
    assert len(SENSORS) == 38
    assert len(BINARY_SENSORS) == 5
    for description in SENSORS + BINARY_SENSORS:
        entity = entities[f"carelink_{description.key}"]
        assert entity.name == f"{prefix} {description.name}"
        assert entity.device_info == expected_device
        assert entity.icon == description.icon
        assert entity.entity_category == description.entity_category
        assert entity.device_class == description.device_class
        if description in SENSORS:
            assert isinstance(entity, SensorEntity)
            assert (
                entity.native_unit_of_measurement
                == description.native_unit_of_measurement
            )
            assert entity.state_class == description.state_class
        else:
            assert isinstance(entity, BinarySensorEntity)
            assert entity.entity_category == "diagnostic"
            assert entity.device_class == "connectivity"
    assert entities["carelink_last_sg_mmol"].native_unit_of_measurement == "mmol/L"
    assert entities["carelink_last_sg_mgdl"].native_unit_of_measurement == "mg/dL"


async def test_values_follow_coordinator_updates(coordinator):
    """Zero readings and attributes survive updates. Only True means connected."""
    entities = await setup_entities(coordinator)
    sensor_entity = entities["carelink_active_insulin"]
    connectivity = entities["carelink_binary_sensor_conduit_in_range"]
    before = coordinator.data.copy()
    assert sensor_entity.native_value is None
    assert sensor_entity.extra_state_attributes == {}
    assert connectivity.is_on is False
    assert coordinator.data == before

    coordinator.data = {
        "active_insulin": 0,
        "active_insulin_attributes": {"amount": 0},
        "binary_sensor_conduit_in_range": True,
    }
    assert sensor_entity.native_value == 0
    assert sensor_entity.extra_state_attributes == {"amount": 0}
    assert connectivity.is_on is True
    for value in (False, None, 1, "true"):
        coordinator.data["binary_sensor_conduit_in_range"] = value
        assert connectivity.is_on is False


async def test_availability(coordinator, monkeypatch):
    """Stale data exceptions never override a failed coordinator refresh."""
    now = datetime(2026, 1, 1, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    entities = await setup_entities(coordinator)
    stale_exceptions = {
        "carelink_last_update_timestamp",
        "carelink_last_sg_timestamp",
        "carelink_last_alarm",
        "carelink_active_notification",
    }

    def available():
        return {key for key, entity in entities.items() if entity.available}

    assert available() == stale_exceptions
    boundary = now - timedelta(hours=2)
    coordinator.data["last_update_timestamp"] = boundary + timedelta(seconds=1)
    assert available() == set(entities)
    coordinator.data["last_update_timestamp"] = boundary
    assert available() == stale_exceptions
    coordinator.last_update_success = False
    assert available() == set()
    coordinator.data["last_update_timestamp"] = now
    assert available() == set()
