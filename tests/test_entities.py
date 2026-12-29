"""Verify CareLink's Home Assistant entity contracts with synthetic pump data."""

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from homeassistant.components.binary_sensor import BinarySensorEntity
from homeassistant.components.sensor import SensorEntity
from homeassistant.helpers.entity import DeviceInfo
from homeassistant.util import dt as dt_util

from custom_components.carelink import binary_sensor, sensor
from custom_components.carelink.const import (
    CONNECTIVITY_SENSORS,
    COORDINATOR,
    DEVICE_PUMP_MODEL,
    DEVICE_PUMP_NAME,
    DEVICE_PUMP_SERIAL,
    DOMAIN,
    SENSORS,
)
from custom_components.carelink.parser import parse_data, resolve_timezone


@pytest.fixture
def coordinator():
    """Provide the coordinator state read by both platforms."""
    return SimpleNamespace(
        last_update_success=True,
        device_identifiers={(DOMAIN, "test")},
        data={
            DEVICE_PUMP_NAME: "Pump 1",
            DEVICE_PUMP_MODEL: "Test model",
            DEVICE_PUMP_SERIAL: "TEST123",
        },
    )


async def setup_entities(coordinator, entry_id="test", **config):
    """Collect entities through Home Assistant's platform entry points."""
    entry = SimpleNamespace(entry_id=entry_id, data=config)
    coordinator.config_entry = entry
    coordinator.scope = entry_id
    coordinator.number = "1"
    hass = SimpleNamespace(data={DOMAIN: {entry.entry_id: {COORDINATOR: coordinator}}})
    entities = []
    for platform in (sensor, binary_sensor):
        await platform.async_setup_entry(hass, entry, entities.extend)
    by_id = {entity.unique_id: entity for entity in entities}
    assert len(by_id) == len(entities) == 48
    return by_id


def pump_device(name, model):
    """Compare complete DeviceInfo objects across HA versions."""
    return DeviceInfo(
        identifiers={(DOMAIN, "test")},
        manufacturer="Medtronic",
        model=model,
        name=name,
    )


@pytest.mark.parametrize("device_name", ["Pump 1", None])
async def test_platform_metadata(coordinator, device_name):
    """Both platforms scope registry IDs to the entry and let HA name the device."""
    coordinator.data[DEVICE_PUMP_NAME] = device_name
    entities = await setup_entities(coordinator)
    expected_device = pump_device(device_name, "Test model")
    assert len(SENSORS) == 38
    assert len(CONNECTIVITY_SENSORS) == 5
    for description in SENSORS + CONNECTIVITY_SENSORS:
        entity = entities[f"carelink_test_{description.key}"]
        assert entity.has_entity_name
        assert entity.translation_key == description.key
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
    assert entities["carelink_test_last_sg_mmol"].native_unit_of_measurement == "mmol/L"
    assert entities["carelink_test_last_sg_mgdl"].native_unit_of_measurement == "mg/dL"
    delayed = entities["carelink_test_reading_delayed"]
    assert delayed.device_info == expected_device
    assert delayed.device_class == "problem"
    assert delayed.has_entity_name
    assert delayed.translation_key == "reading_delayed"
    suspended = entities["carelink_test_pump_suspended"]
    assert isinstance(suspended, BinarySensorEntity)
    assert suspended.device_info == expected_device
    assert suspended.has_entity_name
    assert suspended.translation_key == "pump_suspended"
    assert not suspended.extra_state_attributes
    other = await setup_entities(coordinator, "other")
    assert "carelink_other_pump_suspended" in other
    assert "carelink_other_temp_target" in other
    target = entities["carelink_test_temp_target"]
    assert isinstance(target, BinarySensorEntity)
    assert target.device_info == expected_device
    assert target.device_class is None
    assert target.has_entity_name
    assert target.translation_key == "temp_target"


async def test_translated_entity_names(coordinator):
    """Check all shipped languages and both glucose units against the actual entities."""
    entities = await setup_entities(coordinator)
    component = Path(sensor.__file__).parent
    translations = {
        file.stem: json.loads(file.read_text())["entity"]
        for file in (component / "translations").glob("*.json")
    }
    assert {"de", "en", "fr", "nl", "ru"} <= translations.keys()
    assert (
        translations["en"]
        == json.loads((component / "strings.json").read_text())["entity"]
    )
    for names in translations.values():
        labels = set()
        for entity in entities.values():
            platform = "sensor" if isinstance(entity, SensorEntity) else "binary_sensor"
            description = entity.entity_description
            assert description.translation_key == description.key
            label = names[platform][description.key]["name"]
            assert label.strip() and label not in labels
            labels.add(label)
            if entity.device_class == "blood_glucose_concentration":
                assert entity.native_unit_of_measurement in label


async def test_values_follow_coordinator_updates(coordinator):
    """Zero readings survive updates. Only booleans indicate connectivity."""
    entities = await setup_entities(coordinator)
    sensor_entity = entities["carelink_test_active_insulin"]
    connectivity = entities["carelink_test_binary_sensor_conduit_in_range"]
    before = coordinator.data.copy()
    assert sensor_entity.native_value is None
    assert sensor_entity.extra_state_attributes == {}
    assert connectivity.is_on is None
    assert coordinator.data == before

    coordinator.data = {
        "active_insulin": 0,
        "active_insulin_attributes": {"amount": 0},
        "binary_sensor_conduit_in_range": True,
    }
    assert sensor_entity.native_value == 0
    assert sensor_entity.extra_state_attributes == {"amount": 0}
    assert connectivity.is_on is True
    coordinator.data["binary_sensor_conduit_in_range"] = False
    assert connectivity.is_on is False
    for value in (None, 0, 1, "false", "true", [], {}):
        coordinator.data["binary_sensor_conduit_in_range"] = value
        assert connectivity.is_on is None


@pytest.fixture
def battery_data():
    """A synthetic 780G response with a rechargeable transmitter."""
    return {
        "medicalDeviceFamily": "NGP",
        "medicalDeviceInformation": {"modelNumber": "MMT-1884"},
        "cgmInfo": {"sensorType": "DURABLE"},
        "pumpBatteryLevelPercent": 75,
        "conduitBatteryLevel": 100,
        "gstBatteryLevel": 80,
    }


@pytest.mark.parametrize(
    "model",
    [
        "MMT-1884",
        "MMT-1884XCF",
        "MMT-1884XCU",
        "MMT-1884XCY",
        "MMT-1885",
        "MMT-1885XCE",
        "MMT-1885XCF",
        "MMT-1885XCY",
        "MMT-1886",
        "MMT-1886XCE",
        "MMT-1886XCF",
        "MMT-1886XCY",
    ],
)
async def test_780g_model_sources(coordinator, battery_data, model):
    """A single source or two agreeing sources identify the same pump."""
    entities = await setup_entities(coordinator)
    number = entities["carelink_test_medical_device_model_number"]
    nested = {"medicalDeviceInformation": {"modelNumber": model}}
    legacy = {"pumpModelNumber": model}
    del battery_data["medicalDeviceInformation"]
    for fields in (nested, legacy, {**nested, **legacy}):
        coordinator.data = parse_data({**battery_data, **fields}, UTC)
        assert number.device_info == pump_device(
            coordinator.data[DEVICE_PUMP_NAME], model
        )
        assert number.native_value == model
        assert entities["carelink_test_conduit_battery_status"].native_value == 100
        assert entities["carelink_test_sensor_battery_level"].native_value == 80


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({}, None),
        ({"pumpModelNumber": "MMT-18840"}, "MMT-18840"),
        ({"medicalDeviceInformation": {"modelNumber": "other"}}, "other"),
        ({"pumpModelNumber": "MMT-1884", "medicalDeviceFamily": None}, "MMT-1884"),
        ({"pumpModelNumber": "MMT-1884", "medicalDeviceInformation": []}, None),
        ({"pumpModelNumber": "MMT-1884", "medicalDeviceInformation": None}, None),
        (
            {
                "pumpModelNumber": "MMT-1884",
                "medicalDeviceInformation": {"modelNumber": None},
            },
            None,
        ),
        ({"pumpModelNumber": "  "}, None),
        ({"pumpModelNumber": "MMT-1884\n"}, None),
        ({"pumpModelNumber": "X" * 255}, "X" * 255),
        ({"pumpModelNumber": "X" * 256}, None),
        ({"pumpModelNumber": 1884}, None),
        *[
            (
                {
                    "medicalDeviceInformation": {"modelNumber": "MMT-1884"},
                    "pumpModelNumber": legacy,
                },
                None,
            )
            for legacy in ("MMT-1886", "other", False, [], "", None)
        ],
        (
            {
                "pumpModelNumber": "MMT-1884",
                "medicalDeviceInformation": {"modelNumber": "other"},
            },
            None,
        ),
    ],
)
async def test_unconfirmed_pump_keeps_generic_readings(
    coordinator, battery_data, mock_recent_data, fields, expected
):
    """Missing, malformed or conflicting evidence cannot enable battery triggers."""
    del battery_data["medicalDeviceInformation"]
    raw = {**battery_data, "sgs": mock_recent_data["sgs"], **fields}
    coordinator.data = parse_data(raw, UTC)
    entities = await setup_entities(coordinator)
    number = entities["carelink_test_medical_device_model_number"]
    assert number.device_info == pump_device(
        coordinator.data[DEVICE_PUMP_NAME], expected
    )
    assert number.native_value == expected
    assert entities["carelink_test_last_sg_mgdl"].native_value == 120
    assert entities["carelink_test_pump_battery_level"].native_value == 75
    for key in ("conduit_battery_status", "sensor_battery_level"):
        battery = entities[f"carelink_test_{key}"]
        assert battery.native_value is None
        assert battery.device_class is None


async def test_battery_source_changes(coordinator, battery_data):
    """Only confirmed percentage sources participate in battery automations."""
    entities = await setup_entities(coordinator)
    pump = entities["carelink_test_pump_battery_level"]
    phone = entities["carelink_test_conduit_battery_status"]
    transmitter = entities["carelink_test_sensor_battery_level"]

    def check(*, phone_supported, transmitter_supported, **changes):
        coordinator.data = parse_data({**battery_data, **changes}, UTC)
        for entity, supported, level in (
            (pump, True, 75),
            (phone, phone_supported, 100),
            (transmitter, transmitter_supported, 80),
        ):
            assert entity.native_value == (level if supported else None)
            assert entity.device_class == ("battery" if supported else None)
            assert entity.native_unit_of_measurement == ("%" if supported else None)
            assert entity.state_class == ("measurement" if supported else None)

    for family in (None, "GUARDIAN", "other"):
        check(
            phone_supported=False,
            transmitter_supported=False,
            medicalDeviceFamily=family,
        )
    for model in (None, "MMT-1880", "MMT-18840", "MMT-1884-unknown", []):
        check(
            phone_supported=False,
            transmitter_supported=False,
            medicalDeviceInformation={"modelNumber": model},
        )
    check(phone_supported=True, transmitter_supported=True)
    for cgm in (
        None,
        {},
        "DURABLE",
        {"sensorType": "DISPOSABLE"},
        {"sensorType": "OEM"},
    ):
        check(phone_supported=True, transmitter_supported=False, cgmInfo=cgm)
    check(
        phone_supported=True,
        transmitter_supported=True,
        medicalDeviceInformation={},
        pumpModelNumber="MMT-1885XCE",
    )


@pytest.mark.parametrize(
    ("field", "unique_id"),
    [
        ("pumpBatteryLevelPercent", "carelink_test_pump_battery_level"),
        ("conduitBatteryLevel", "carelink_test_conduit_battery_status"),
        ("gstBatteryLevel", "carelink_test_sensor_battery_level"),
    ],
)
async def test_battery_percentage_readings(coordinator, battery_data, field, unique_id):
    """Missing and invalid levels are unknown, even after a valid reading."""
    raw = battery_data
    coordinator.data = parse_data(raw, UTC)
    battery = (await setup_entities(coordinator))[unique_id]

    def check(expected):
        coordinator.data = parse_data(raw, UTC)
        assert battery.device_class == "battery"
        assert battery.native_unit_of_measurement == "%"
        assert battery.native_value == expected

    for value in (100, 20, 19.5, 0):
        raw[field] = value
        check(value)
    del raw[field]
    check(None)
    for invalid in (
        None,
        -1,
        101,
        255,
        False,
        True,
        "20",
        "low",
        {},
        [],
        float("nan"),
        float("inf"),
        -float("inf"),
    ):
        raw[field] = invalid
        check(None)
    raw[field] = 42
    check(42)


async def test_availability(coordinator, monkeypatch):
    """Only diagnostic outcomes remain visible during a failed refresh."""
    now = datetime(2026, 1, 1, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    entities = await setup_entities(coordinator)
    diagnostics = {"carelink_test_refresh_status", "carelink_test_nightscout_status"}
    stale_exceptions = diagnostics | {
        "carelink_test_last_update_timestamp",
        "carelink_test_last_sg_timestamp",
        "carelink_test_last_alarm",
        "carelink_test_active_notification",
        "carelink_test_reading_delayed",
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
    assert available() == diagnostics
    coordinator.data["last_update_timestamp"] = now
    assert available() == diagnostics


async def test_reading_delay_per_entry(coordinator, monkeypatch):
    """Repeated responses age independently of the connection and per-entry setting."""
    now = datetime(2026, 1, 1, 12, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    entities = await setup_entities(coordinator)
    delayed = entities["carelink_test_reading_delayed"]
    other = await setup_entities(coordinator, "other", reading_delay_minutes=20)
    later = other["carelink_other_reading_delayed"]
    assert delayed.is_on is None
    coordinator.data["last_sg_timestamp"] = now
    assert delayed.is_on is False
    now += timedelta(minutes=15, seconds=-1)
    assert delayed.is_on is False
    now += timedelta(seconds=1)
    assert delayed.is_on is True
    assert later.is_on is False
    now += timedelta(minutes=5)
    assert later.is_on is True
    now -= timedelta(minutes=21)
    assert delayed.is_on is None


@pytest.mark.parametrize(
    ("wall_time", "utc_now", "expected"),
    [
        ("2026-03-29T01:55", "2026-03-29T01:05", False),  # Spring forward
        ("2026-03-29T02:05", "2026-03-29T01:30", None),  # Nonexistent
        ("2026-10-25T02:05", "2026-10-25T01:10", None),  # Ambiguous
        ("2026-10-25T01:55", "2026-10-25T01:05", True),
        ("invalid", "2026-01-15T12:00", None),
    ],
)
async def test_reading_delay_wall_clock(
    coordinator, mock_recent_data, monkeypatch, wall_time, utc_now, expected
):
    now = datetime.fromisoformat(utc_now).replace(tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    mock_recent_data["clientTimeZoneName"] = "W. Europe Standard Time"
    mock_recent_data["sgs"] = [
        {
            "timestamp": wall_time + ":00.000Z",
            "sg": 120,
            "sensorState": "NO_ERROR_MESSAGE",
        }
    ]
    coordinator.data = parse_data(mock_recent_data, resolve_timezone(mock_recent_data))
    entities = await setup_entities(coordinator)
    assert entities["carelink_test_reading_delayed"].is_on is expected


async def test_temp_target_snapshot(coordinator, monkeypatch, caplog):
    """Only the current pump banner can confirm a temporary target."""
    now = datetime(2026, 1, 15, 12, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    target = (await setup_entities(coordinator))["carelink_test_temp_target"]
    raw = {
        "lastConduitDateTime": "2026-01-15T12:00:00.000Z",
        "sgs": [
            {
                "sg": 150,
                "sensorState": "NO_ERROR_MESSAGE",
                "timestamp": "2026-01-15T11:55",
            }
        ],
        "markers": [{"type": "TEMP_TARGET", "timestamp": "2026-01-15T11:00"}],
    }

    def check(expected, attributes):
        coordinator.data = parse_data(raw, UTC)
        assert target.available
        assert target.is_on is expected
        assert target.extra_state_attributes == attributes

    check(None, {})
    other = {"type": "TEMP_BASAL", "timeRemaining": 30}
    active = {"type": "TEMP_TARGET", "timeRemaining": 45, "notes": "private-banner"}
    raw["pumpBannerState"] = [other, active]
    check(True, {"time_remaining": 45})
    assert "private-banner" not in repr(coordinator.data)
    assert "private-banner" not in caplog.text
    raw["pumpBannerState"] = []
    check(False, {})
    raw["pumpBannerState"] = [other]
    check(False, {})
    for incomplete in (
        None,
        {},
        "TEMP_TARGET",
        [None],
        [{}],
        [other, {"type": ""}],
        [{"type": "UNRECOGNIZED"}],
        [{"type": []}],
    ):
        raw["pumpBannerState"] = incomplete
        check(None, {})
    raw["pumpBannerState"] = [{"type": "TEMP_TARGET", "timeRemaining": 0}]
    check(None, {})
    raw["pumpBannerState"] = [{"type": "TEMP_TARGET"}]
    check(True, {})
    for invalid in (None, True, -1, "45", 2.5, {}, []):
        raw["pumpBannerState"] = [{"type": "TEMP_TARGET", "timeRemaining": invalid}]
        check(True, {})


@pytest.mark.parametrize(
    ("wall_time", "utc_now", "expected_minutes"),
    [
        ("2026-03-29T01:55", "2026-03-29T01:15", 40),  # Spring forward
        ("2026-10-25T01:55", "2026-10-25T00:15", 40),  # Before the fall-back
        ("2026-10-25T01:55", "2026-10-25T01:15", None),  # After the fall-back
        ("2026-03-29T02:05", "2026-03-29T01:30", None),  # Nonexistent
        ("2026-10-25T02:05", "2026-10-25T01:10", None),  # Ambiguous
        ("2026-01-15T13:05", "2026-01-15T12:00", None),  # Future
    ],
)
async def test_temp_target_wall_clock(
    coordinator, monkeypatch, wall_time, utc_now, expected_minutes
):
    """Age the reported minutes in UTC even if the local clock changes."""
    now = datetime.fromisoformat(utc_now).replace(tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    raw = {
        "clientTimeZoneName": "W. Europe Standard Time",
        "lastConduitDateTime": wall_time + ":00.000Z",
        "pumpBannerState": [{"type": "TEMP_TARGET", "timeRemaining": 60}],
    }
    coordinator.data = parse_data(raw, resolve_timezone(raw))
    target = (await setup_entities(coordinator))["carelink_test_temp_target"]
    assert target.available
    if expected_minutes is None:
        assert target.is_on is None
        assert target.extra_state_attributes == {}
    else:
        assert target.is_on is True
        assert target.extra_state_attributes == {"time_remaining": expected_minutes}


async def test_status_metadata_and_translations(coordinator):
    """Expose only fixed, translated enum values for each config entry."""
    entities = await setup_entities(coordinator)
    component = Path(sensor.__file__).parent
    translations = [
        component / "strings.json",
        *sorted((component / "translations").glob("*.json")),
    ]
    for key, options in {
        "refresh_status": {"not_run", "success", "failure"},
        "nightscout_status": {
            "not_run",
            "disabled",
            "success",
            "failure",
            "partial_failure",
            "no_new_records",
        },
    }.items():
        status = entities[f"carelink_test_{key}"]
        assert status.device_class == "enum"
        assert status.entity_category == "diagnostic"
        assert status.device_info is None
        assert status.has_entity_name
        assert status.translation_key == key
        assert set(status.options) == options
        assert not status.extra_state_attributes
        for translation in translations:
            labels = json.loads(translation.read_text())["entity"]["sensor"][key]
            assert labels["name"].strip()
            assert labels["state"].keys() == options
            assert len(
                {name.strip() for name in labels["state"].values() if name.strip()}
            ) == len(options)
