"""Conversion of CareLink dates, readings, markers and alarms."""

from datetime import datetime

import pytest

from custom_components.carelink.parser import (
    convert_date_to_isodate,
    get_active_notification,
    get_last_marker,
    latest_readings,
)


@pytest.mark.parametrize("milliseconds", ["000", "123"])
def test_carelink_wall_time(milliseconds):
    value = convert_date_to_isodate(f"2024-06-20T15:30:45.{milliseconds}Z")
    assert value == datetime(2024, 6, 20, 15, 30, 45)


def test_latest_readings():
    def reading(hour, state="NO_ERROR_MESSAGE"):
        return {
            "timestamp": f"2024-01-15T{hour:02}:00:00.000Z",
            "sg": hour,
            "sensorState": state,
        }

    first, second = reading(15), reading(14)
    readings = [second, reading(16, "ERROR"), first, reading(13)]
    assert latest_readings(readings) == [first, second]
    assert latest_readings([first]) == [first]
    assert latest_readings([]) == []


def test_invalid_readings_are_logged(caplog):
    assert latest_readings(None) == []
    record = caplog.records[-1]
    assert "sg data could not be tracked" in record.getMessage()
    assert record.exc_info is not None


@pytest.mark.parametrize(
    ("cleared_ids", "active"),
    [
        ([], False),
        (["alarm"], False),
        (["other"], True),
        (["alarm", "other"], False),
    ],
)
def test_notification_history(cleared_ids, active):
    """Preserve the current interpretation of an empty history."""
    alarm = {"GUID": "alarm"}
    history = {
        "clearedNotifications": [
            {"referenceGUID": guid, "dateTime": f"2024-01-15T12:0{i}:00.000Z"}
            for i, guid in enumerate(cleared_ids)
        ]
    }
    assert get_active_notification(alarm, history) == (alarm if active else None)


def test_unparseable_notifications_are_logged(caplog):
    alarm = {"GUID": "alarm"}
    assert get_active_notification(alarm, None) == alarm
    record = caplog.records[-1]
    assert "active notification" in record.getMessage()
    assert record.exc_info is not None


@pytest.mark.parametrize(
    "kind",
    [
        "MEAL",
        "INSULIN",
        "AUTO_BASAL_DELIVERY",
        "AUTO_MODE_STATUS",
        "LOW_GLUCOSE_SUSPENDED",
    ],
)
def test_latest_marker(kind):
    markers = [
        {
            "type": kind,
            "timestamp": f"2024-01-15T{hour:02}:00:00.000Z",
            "amount": hour,
            "version": 1,
            "kind": "detail",
            "index": 1,
            "views": [],
        }
        for hour in (8, 18, 12)
    ]
    assert get_last_marker(kind, markers) == {
        "DATETIME": datetime(2024, 1, 15, 18),
        "ATTRS": {"type": kind, "timestamp": "2024-01-15T18:00:00.000Z", "amount": 18},
    }
    assert get_last_marker("MISSING", markers) is None
    assert get_last_marker(kind, []) is None


def test_unparseable_markers_are_logged_with_type(caplog):
    assert get_last_marker("MEAL", None) is None
    record = caplog.records[-1]
    assert "the marker with type 'MEAL'" in record.getMessage()
    assert record.exc_info is not None
