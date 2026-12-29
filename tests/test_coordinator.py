"""Exercise an update from the CareLink response through to sensor data."""

import logging
from copy import deepcopy
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest
from homeassistant.core import HomeAssistant
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.carelink import CarelinkCoordinator, const


def make_coordinator(client, uploader):
    hass = HomeAssistant(".")
    entry = MagicMock(entry_id="test", data={})
    hass.data[const.DOMAIN] = {
        "test": {const.CLIENT: client, const.UPLOADER: {"1": uploader}}
    }
    return CarelinkCoordinator(hass, entry, timedelta(seconds=60))


async def refresh(response, uploader=None):
    """Run a single poll with no external requests."""
    client = AsyncMock()
    client.get_recent_data.return_value = response
    coordinator = make_coordinator(client, uploader)
    data = await CarelinkCoordinator._async_update_data(coordinator)
    client.login.assert_awaited_once()
    client.get_recent_data.assert_awaited_once()
    return data


@pytest.mark.parametrize("legacy_model", ["MMT-1886", "MMT-1780"])
async def test_update_preserves_response_and_upload(
    mock_recent_data, caplog, legacy_model
):
    caplog.set_level(logging.DEBUG)
    marker = {
        "timestamp": "2024-01-15T12:00:00.000Z",
        "type": "MEAL",
        "version": 1,
        "amount": 0,
    }
    mock_recent_data.update(
        clientTimeZoneName="W. Europe Standard Time",
        firstName="private-sample",
        pumpBatteryLevelPercent=0,
        pumpModelNumber=legacy_model,
        medicalDeviceFamily="NGP",
        cgmInfo={"sensorType": "DURABLE"},
        gstBatteryLevel=255,
        conduitBatteryLevel=0,
        conduitInRange=False,
        pumpSuspended=True,
        markers=[marker],
    )
    mock_recent_data["sgs"].reverse()
    mock_recent_data["medicalDeviceInformation"]["modelNumber"] = "MMT-1886"
    original = deepcopy(mock_recent_data)
    uploader = AsyncMock()
    data = await refresh({"patientData": mock_recent_data}, uploader)
    zone = ZoneInfo("Europe/Berlin")
    noon = datetime(2024, 1, 15, 12, tzinfo=zone)
    assert data["last_sg_timestamp"] == data["last_update_timestamp"] == noon
    assert data["last_sg_mgdl"] == 120
    assert data["last_sg_mmol"] == 6.66
    assert data["last_sg_delta"] == 2
    assert data["last_marker_meal"] == noon
    assert data["last_marker_meal_attributes"] == {
        "timestamp": marker["timestamp"],
        "type": "MEAL",
        "amount": 0,
    }
    assert data["active_insulin_attributes"] == {
        "last_update": noon.replace(hour=11, minute=30)
    }
    assert data["pump_battery_level"] == 0
    if legacy_model == "MMT-1886":
        assert data["sensor_battery_level"] is None
        assert data["conduit_battery_status"] == 0
    else:
        assert "sensor_battery_level" not in data
        assert "conduit_battery_status" not in data
    assert data["binary_sensor_conduit_in_range"] is False
    assert data["pump_suspended"] is True
    assert data["medical_device_system_id"] == "MOCK_SYSTEM_ID"
    assert data["pump serial"] == "MOCK123456"
    for private in ("private-sample", "MOCK_SYSTEM_ID", "MOCK123456", "mock-guid"):
        assert private not in caplog.text
    assert mock_recent_data == original
    uploader.send_recent_data.assert_awaited_once_with(original, zone)


@pytest.mark.parametrize(
    "placeholder", ["", [], {}, None], ids=["string", "list", "object", "null"]
)
async def test_empty_placeholders_do_not_hide_readings(mock_recent_data, placeholder):
    mock_recent_data["sgs"].insert(1, placeholder)
    data = await refresh(mock_recent_data)
    assert data["last_sg_mgdl"] == 120
    assert data["last_sg_mmol"] == 6.66
    assert data["last_sg_delta"] == 2
    assert data["last_sg_timestamp"].replace(tzinfo=None) == datetime(2024, 1, 15, 12)


async def test_only_null_readings_leave_glucose_unknown(mock_recent_data):
    mock_recent_data["sgs"] = [None]
    data = await refresh(mock_recent_data)
    for key in ("last_sg_mgdl", "last_sg_mmol", "last_sg_delta", "last_sg_timestamp"):
        assert data.get(key) is None


@pytest.mark.parametrize("logged_in", [False, True])
async def test_failed_login_or_missing_response_is_not_an_empty_update(logged_in):
    client, uploader = AsyncMock(), AsyncMock()
    client.login.return_value = logged_in
    client.get_recent_data.return_value = None
    coordinator = make_coordinator(client, uploader)
    with pytest.raises(UpdateFailed):
        await CarelinkCoordinator._async_update_data(coordinator)
    assert client.get_recent_data.await_count == int(logged_in)
    uploader.send_recent_data.assert_not_awaited()


@pytest.mark.parametrize("response", [{}, {"patientData": None}])
async def test_empty_update(response):
    data = await refresh(response)
    assert data.get("last_sg_mgdl") is None
    assert data["last_alarm"] is None
    assert data["last_marker_insulin"] is None
    assert data["active_insulin_attributes"] == {}


async def test_unknown_zone_is_local_to_this_update():
    zones = const.MS_TIMEZONE_TO_IANA_MAP.copy()
    data = await refresh(
        {
            "clientTimeZoneName": "unknown-sample",
            "averageSG": 0,
            "activeInsulin": {"amount": 0},
        }
    )
    assert data["client_timezone"] == "unknown-sample"
    assert data["active_insulin"] == data["average_glucose_level_mmol"] == 0
    assert const.MS_TIMEZONE_TO_IANA_MAP == zones


@pytest.mark.parametrize(
    ("fault", "expected"),
    [
        ("820", "BC_MESSAGE_BASAL_STARTED"),
        ("alert.sg.threshold.low", "alert.sg.threshold.low"),
        (None, "UNKNOWN"),
        (99999, "UNKNOWN"),
    ],
)
async def test_alarm_and_notification(mock_recent_data, fault, expected):
    alarm = mock_recent_data["lastAlarm"]
    alarm["faultId"] = fault
    mock_recent_data["notificationHistory"]["clearedNotifications"] = [
        {"referenceGUID": "another", "dateTime": alarm["dateTime"]}
    ]
    data = await refresh(mock_recent_data)
    assert data["last_alarm_attributes"]["messageId"] == expected
    assert data["last_alarm_attributes"]["dateTime"] == datetime(2024, 1, 15, 10)
    assert data["active_notification"] == data["last_alarm"]
    assert data["active_notification_attributes"] == data["last_alarm_attributes"]


@pytest.mark.parametrize("amount", [None, -1, "NaN"])
async def test_invalid_active_insulin_is_unavailable(amount):
    data = await refresh({"activeInsulin": {"amount": amount}})
    assert data.get("active_insulin") is None
    assert not data.get("active_insulin_attributes")


async def test_failed_refresh_then_recovery(tmp_path, caplog, mock_recent_data):
    """Check the coordinator's failure and recovery through Home Assistant."""
    caplog.set_level(logging.DEBUG)
    hass = HomeAssistant(str(tmp_path))
    entry = MagicMock(entry_id="sample")
    client = AsyncMock()
    hass.data[const.DOMAIN] = {entry.entry_id: {const.CLIENT: client}}
    coordinator = CarelinkCoordinator(hass, entry, timedelta(seconds=60))
    client.get_recent_data.side_effect = [
        {"lastConduitDateTime": "invalid-sample"},
        mock_recent_data,
    ]
    await coordinator.async_refresh()
    assert not coordinator.last_update_success
    assert isinstance(coordinator.last_exception, UpdateFailed)
    assert coordinator.last_exception.__context__ is None
    assert "Invalid CareLink response (ValueError)" in caplog.text
    assert "invalid-sample" not in caplog.text

    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert coordinator.data["last_sg_mgdl"] == 120
    await coordinator.async_shutdown()
