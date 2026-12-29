"""Tests for consistent pump alarm code handling in parser and Nightscout."""

import json
from copy import deepcopy
from zoneinfo import ZoneInfo

import httpx
import pytest

from custom_components.carelink import const
from custom_components.carelink.api import UTC
from custom_components.carelink.parser import parse_data


@pytest.fixture
def posted_entries(mock_nightscout_uploader):
    """Capture each Nightscout endpoint and JSON body in upload order."""
    entries = []

    async def capture(url, headers, data):
        entries.append((url, json.loads(data)))
        return httpx.Response(200)

    mock_nightscout_uploader.post_async = capture
    return entries


@pytest.mark.parametrize(
    ("fault_id", "expected_ha", "expected_ns"),
    [
        (
            105,
            "BC_MESSAGE_TIME_REMAINING_CHANGE_RESERVOIR",
            "TIME_REMAINING_CHANGE_RESERVOIR",
        ),
        (
            "105",
            "BC_MESSAGE_TIME_REMAINING_CHANGE_RESERVOIR",
            "TIME_REMAINING_CHANGE_RESERVOIR",
        ),
        (105.5, "UNKNOWN", "Unknown"),
        ("105.5", "UNKNOWN", "Unknown"),
        ("105.50", "UNKNOWN", "Unknown"),
        (99999, "UNKNOWN", "Unknown"),
        (None, "UNKNOWN", "Unknown"),
        ("alert.sg.threshold.low", "alert.sg.threshold.low", "alert.sg.threshold.low"),
        (True, "UNKNOWN", "Unknown"),
    ],
)
async def test_alarm_code_interpretation_consistent(
    mock_recent_data,
    mock_nightscout_uploader,
    posted_entries,
    fault_id,
    expected_ha,
    expected_ns,
):
    """Legacy integer, decimal, unknown, missing, and Simplera codes match across HA and Nightscout."""
    data = deepcopy(mock_recent_data)
    alarm = data["lastAlarm"]
    if fault_id is None:
        alarm.pop("faultId", None)
    else:
        alarm["faultId"] = fault_id
    data["notificationHistory"] = {
        "clearedNotifications": [
            {
                "type": "ALARM",
                "dateTime": alarm["dateTime"],
                "referenceGUID": "other-guid",
                **({"faultId": fault_id} if fault_id is not None else {}),
            }
        ]
    }

    parsed = parse_data(data, ZoneInfo("UTC"))
    attrs = parsed[const.SENSOR_KEY_LAST_ALARM_ATTRS]
    assert attrs["messageId"] == expected_ha
    if fault_id is not None:
        assert attrs["faultId"] == fault_id
    assert (
        parsed[const.SENSOR_KEY_ACTIVE_NOTIFICATION]
        == parsed[const.SENSOR_KEY_LAST_ALARM]
    )
    assert (
        parsed[const.SENSOR_KEY_ACTIVE_NOTIFICATION_ATTRS]["messageId"] == expected_ha
    )

    ns_payload = {
        "notificationHistory": {
            "clearedNotifications": [
                {
                    "type": "ALARM",
                    "dateTime": "2024-01-15T12:00:00.000-00:00",
                    **({"faultId": fault_id} if fault_id is not None else {}),
                }
            ]
        }
    }
    await mock_nightscout_uploader.send_recent_data(ns_payload, UTC)
    notes = [
        body["notes"]
        for url, body in posted_entries
        if url.endswith("/treatments") and body.get("eventType") == "Note"
    ]
    assert notes == [expected_ns]


async def test_decimal_alarm_activation_clearing_and_repeat_poll(
    mock_recent_data,
    mock_nightscout_uploader,
    posted_entries,
):
    """Decimal alarm activates, clears cleanly, and repeat polls do not duplicate Nightscout uploads."""
    active_raw = deepcopy(mock_recent_data)
    active_raw["lastAlarm"] = {
        "dateTime": "2024-01-15T12:00:00.000-00:00",
        "GUID": "alarm-decimal-1",
        "faultId": 105.5,
    }
    active_raw["notificationHistory"] = {
        "clearedNotifications": [
            {
                "type": "ALARM",
                "dateTime": "2024-01-15T11:00:00.000-00:00",
                "referenceGUID": "earlier-guid",
                "faultId": 105.5,
            }
        ]
    }

    parsed_active = parse_data(active_raw, ZoneInfo("UTC"))
    assert parsed_active[const.SENSOR_KEY_ACTIVE_NOTIFICATION] is not None
    assert (
        parsed_active[const.SENSOR_KEY_ACTIVE_NOTIFICATION_ATTRS]["messageId"]
        == "UNKNOWN"
    )
    assert parsed_active[const.SENSOR_KEY_ACTIVE_NOTIFICATION_ATTRS]["faultId"] == 105.5

    cleared_raw = deepcopy(active_raw)
    cleared_raw["notificationHistory"]["clearedNotifications"].append(
        {
            "type": "ALARM",
            "dateTime": "2024-01-15T12:05:00.000-00:00",
            "referenceGUID": "alarm-decimal-1",
            "faultId": 105.5,
        }
    )
    parsed_cleared = parse_data(cleared_raw, ZoneInfo("UTC"))
    assert parsed_cleared[const.SENSOR_KEY_ACTIVE_NOTIFICATION] is None
    assert parsed_cleared[const.SENSOR_KEY_LAST_ALARM_ATTRS]["messageId"] == "UNKNOWN"
    assert parsed_cleared[const.SENSOR_KEY_LAST_ALARM_ATTRS]["faultId"] == 105.5

    ns_payload = {"notificationHistory": cleared_raw["notificationHistory"]}
    await mock_nightscout_uploader.send_recent_data(ns_payload, UTC)
    first_count = len(posted_entries)
    assert first_count == 2
    assert all(body["notes"] == "Unknown" for _, body in posted_entries)

    # Repeat poll with identical notification history must not duplicate uploads.
    await mock_nightscout_uploader.send_recent_data(ns_payload, UTC)
    assert len(posted_entries) == first_count
