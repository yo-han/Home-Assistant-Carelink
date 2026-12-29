"""Replay synthetic alarm codes through HA, its alert blueprint and Nightscout."""

import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import httpx
import pytest
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er

from custom_components.carelink.parser import parse_data

from . import test_multiple_links as links
from .blueprints import running_blueprint
from .test_alerts_blueprint import SOURCES

service = links.service
household = links.household
SAMPLE = "synthetic-alarm-detail"


@dataclass
class Pump:
    hass: HomeAssistant
    entry: ConfigEntry
    raw: dict
    sent: list

    def row(self, key):
        return links.sample(self.hass, self.entry, "1", key)

    def state(self, key):
        return self.hass.states.get(self.row(key).entity_id)

    def uploads(self, endpoint):
        return [body for path, _, body in self.sent if path.endswith("/" + endpoint)]

    async def poll(self):
        self.sent.clear()
        coordinator = self.hass.data["carelink"][self.entry.entry_id]["people"]["1"]
        await coordinator.async_refresh()
        await self.hass.async_block_till_done()
        assert coordinator.last_update_success
        assert coordinator.nightscout_status in ("success", "no_new_records")
        assert self.uploads("devicestatus")


@pytest.fixture
async def pump(tmp_path, household):
    readings, _, _, sent, _ = household
    raw = readings[links.FIRST]
    stamp = (datetime.now(UTC) - timedelta(minutes=3)).isoformat(timespec="seconds")
    raw["sgs"][0]["timestamp"] = stamp
    raw.update(
        lastConduitDateTime=stamp,
        medicalDeviceFamily="NGP",
        medicalDeviceInformation={"modelNumber": "MMT-1884"},
        pumpModelNumber="MMT-1884",
        cgmInfo={"sensorType": "DISPOSABLE"},
        markers=[],
        lastSGTrend="FLAT",
    )
    for key in ("gstBatteryLevel", "activeInsulin", "lastAlarm"):
        raw.pop(key)
    actions = {"on_notification": [{"event": "test_notification"}]}
    async with running_blueprint(tmp_path, "alerts", SOURCES | actions) as hass:
        entry = await links.install(hass)
        yield Pump(hass, entry, raw, sent)


async def observe_notifications(pump):
    for key, source in (
        ("binary_sensor_conduit_in_range", "connection"),
        ("pump_suspended", "suspension"),
        ("active_notification", "notification"),
    ):
        er.async_get(pump.hass).async_update_entity(
            pump.row(key).entity_id, new_entity_id=SOURCES[source]
        )
    await pump.hass.async_block_till_done()
    events = []

    @callback
    def observe(event):
        events.append(event.event_type)

    pump.hass.bus.async_listen("test_notification", observe)
    return events


def note(stamp, message):
    return {
        "timestamp": int(datetime.fromisoformat(stamp).timestamp() * 1000),
        "enteredBy": "Home Assistant Carelink",
        "created_at": stamp,
        "eventType": "Note",
        "notes": message,
    }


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
        (105.0, "UNKNOWN", "Unknown"),
        ("105.00", "UNKNOWN", "Unknown"),
        ("1_05", "UNKNOWN", "Unknown"),
        ("+105", "UNKNOWN", "Unknown"),
        ("１０５", "UNKNOWN", "Unknown"),
        ("1.05e2", "UNKNOWN", "Unknown"),
        pytest.param("1" * 5000, "UNKNOWN", "Unknown", id="oversized-code"),
        ("", "UNKNOWN", "Unknown"),
        (99999, "UNKNOWN", "Unknown"),
        (None, "UNKNOWN", "Unknown"),
        ("alert.sg.threshold.low", "alert.sg.threshold.low", "alert.sg.threshold.low"),
        (True, "UNKNOWN", "Unknown"),
        ({"detail": SAMPLE}, "UNKNOWN", "Unknown"),
        ([SAMPLE], "UNKNOWN", "Unknown"),
    ],
)
async def test_alarm_code_interpretation_consistent(
    pump, fault_id, expected_ha, expected_ns, caplog
):
    """Preserve the original scalar ID, independent of the displayed message."""
    caplog.set_level(logging.DEBUG, logger="custom_components.carelink")
    events = await observe_notifications(pump)
    stamp = pump.raw["lastConduitDateTime"]
    code = {} if fault_id is None else {"faultId": fault_id}
    pump.raw["lastAlarm"] = {"GUID": "current", "dateTime": stamp, **code}
    cleared = [{"dateTime": stamp, "referenceGUID": "previous"}]
    pump.raw["notificationHistory"] = {"clearedNotifications": cleared}

    for _ in range(2):
        await pump.poll()
        assert events == ["test_notification"]
        assert not pump.uploads("treatments")
        for key in ("last_alarm", "active_notification"):
            alarm = pump.state(key)
            assert alarm.state == stamp
            if type(fault_id) in (str, int, float):
                assert alarm.attributes["faultId"] == fault_id
                assert type(alarm.attributes["faultId"]) is type(fault_id)
            else:
                assert "faultId" not in alarm.attributes
            assert alarm.attributes["messageId"] == expected_ha

    cleared.append(
        {"dateTime": stamp, "referenceGUID": "current", "type": "ALARM", **code}
    )
    await pump.poll()
    assert pump.state("active_notification").state == "unknown"
    assert pump.state("last_alarm").attributes["messageId"] == expected_ha
    assert pump.uploads("treatments") == [note(stamp, expected_ns)]
    await pump.poll()
    assert not pump.uploads("treatments")
    assert events == ["test_notification"]
    assert SAMPLE not in caplog.text


@pytest.mark.parametrize("value", [float("inf"), -float("inf"), float("nan")])
def test_nonfinite_alarm_code(mock_recent_data, value):
    """A malformed number must not abort the poll or reach HA attributes."""
    mock_recent_data["lastAlarm"]["faultId"] = value
    data = parse_data(mock_recent_data, ZoneInfo("UTC"))
    attrs = data["last_alarm_attributes"]
    assert attrs["messageId"] == "UNKNOWN"
    assert "faultId" not in attrs
    assert data["pump_battery_level"] == 75


async def test_decimal_alarm_activation_clearing_and_repeat_poll(pump):
    """A distinct occurrence after a switch to Flex must still fire."""
    events = await observe_notifications(pump)
    stamp = pump.raw["lastConduitDateTime"]
    cleared = [{"referenceGUID": "older", "dateTime": stamp}]
    pump.raw["notificationHistory"] = {"clearedNotifications": cleared}
    pump.raw.update(
        pumpModelNumber="MMT-8062",
        medicalDeviceInformation={"modelNumber": "MMT-8062"},
    )
    pump.raw.pop("medicalDeviceFamily")
    for count, code in enumerate((105.5, "105.50"), start=1):
        guid = f"synthetic-{count}"
        pump.raw["lastAlarm"] = {"dateTime": stamp, "GUID": guid, "faultId": code}
        await pump.poll()
        assert events == ["test_notification"] * count
        active = pump.state("active_notification")
        assert active.attributes["faultId"] == code
        assert active.attributes["messageId"] == "UNKNOWN"
        assert not pump.uploads("treatments")

        cleared.append(
            {"dateTime": stamp, "referenceGUID": guid, "type": "ALERT", "faultId": code}
        )
        await pump.poll()
        assert pump.uploads("treatments") == [note(stamp, "Unknown")]
        assert pump.state("active_notification").state == "unknown"
        await pump.poll()
        assert not pump.uploads("treatments")
        assert events == ["test_notification"] * count
        stamp = (datetime.fromisoformat(stamp) + timedelta(seconds=1)).isoformat()

    pump.sent.clear()
    assert await pump.hass.config_entries.async_reload(pump.entry.entry_id)
    await pump.hass.async_block_till_done()
    assert not pump.uploads("treatments")
    assert events == ["test_notification"] * 2


async def test_legacy_and_decimal_alarm_at_same_time(pump):
    stamp = pump.raw["lastConduitDateTime"]
    pump.raw["notificationHistory"] = {
        "clearedNotifications": [
            {"dateTime": stamp, "type": "MESSAGE", "faultId": code}
            for code in (105, 105.5, "105", "105.50", 0.000001, 0.000002)
        ]
    }
    await pump.poll()
    assert pump.uploads("treatments") == [
        note(stamp, "TIME_REMAINING_CHANGE_RESERVOIR"),
        note(stamp, "Unknown"),
        note(stamp, "Unknown"),
        note(stamp, "Unknown"),
    ]
    pump.raw["notificationHistory"]["clearedNotifications"][-2]["faultId"] = "0.0000010"
    await pump.poll()
    assert not pump.uploads("treatments")


def previous_upload(tmp_path, stamp, message):
    """Seed the exact file format written before the alarm code change."""
    path = tmp_path / "carelink_ns_dedup_test_entry.json"
    saved = (datetime.now(UTC) - timedelta(hours=12)).isoformat()
    old = f"Note|{stamp}||||{message}|"
    path.write_text(json.dumps({hashlib.sha256(old.encode()).hexdigest(): saved}))
    return path, saved


@pytest.fixture
def nightscout(mock_nightscout_uploader):
    sent = []
    responses = []

    async def capture(url, headers, data):
        if url.endswith("/treatments"):
            sent.append(json.loads(data))
            if responses:
                return httpx.Response(responses.pop(0))
        return httpx.Response(200)

    mock_nightscout_uploader.post_async = capture

    async def upload(history):
        data = {
            "medicalDeviceInformation": {"modelNumber": "MMT-1884"},
            "pumpModelNumber": "MMT-1884",
            "conduitBatteryStatus": "OK",
            "conduitBatteryLevel": 100,
            "systemStatusMessage": "OK",
            "pumpSuspended": False,
            "pumpBatteryLevelPercent": 75,
            "notificationHistory": {"clearedNotifications": history},
        }
        return await mock_nightscout_uploader.send_recent_data(data, UTC)

    return upload, sent, responses


@pytest.mark.parametrize(
    ("code", "previous", "repeat"),
    [
        (105.5, "TIME_REMAINING_CHANGE_RESERVOIR", "105.500"),
        ("105.50", "105.50", 105.5),
        (910.25, "Unknown", "910.250"),
        ([SAMPLE], f"['{SAMPLE}']", [SAMPLE]),
        ({"detail": SAMPLE}, f"{{'detail': '{SAMPLE}'}}", {"detail": SAMPLE}),
    ],
)
async def test_alarm_upgrade(tmp_path, nightscout, code, previous, repeat, caplog):
    caplog.set_level(logging.DEBUG, logger="custom_components.carelink")
    upload, sent, _ = nightscout
    stamp = "2024-01-15T12:00:00+00:00"
    path, saved = previous_upload(tmp_path, stamp, previous)
    alarm = {"type": "ALARM", "dateTime": stamp, "faultId": code}
    assert await upload([alarm]) == "no_new_records"
    assert sent == []
    assert list(json.loads(path.read_text()).values()) == [saved]
    alarm["faultId"] = repeat
    assert await upload([alarm]) == "no_new_records"
    assert sent == []
    alarm["dateTime"] = "2024-01-15T12:00:01+00:00"
    assert await upload([alarm]) == "success"
    assert sent == [note(alarm["dateTime"], "Unknown")]
    assert SAMPLE not in path.read_text()
    assert SAMPLE not in caplog.text


@pytest.mark.parametrize("reverse", [False, True])
async def test_alarm_upgrade_and_retry(tmp_path, nightscout, reverse):
    upload, sent, responses = nightscout
    stamp = "2024-01-15T12:00:00+00:00"
    path, saved = previous_upload(tmp_path, stamp, "TIME_REMAINING_CHANGE_RESERVOIR")
    responses.append(503)
    first, second = ("ALARM", "ALERT") if reverse else ("ALERT", "ALARM")
    history = [
        {"type": first, "dateTime": stamp, "faultId": 105},
        {"type": second, "dateTime": stamp, "faultId": 105.5},
    ]
    assert await upload(history) == "partial_failure"
    assert sent == [note(stamp, "Unknown")]
    assert list(json.loads(path.read_text()).values()) == [saved]
    # The integer alarm drops out of history before retrying the decimal.
    history.pop(0)
    assert await upload(history) == "success"
    assert sent == [note(stamp, "Unknown")] * 2
    history.append(dict(history[0], faultId="105.60"))
    assert await upload(history) == "success"
    assert sent == [note(stamp, "Unknown")] * 3
    history.reverse()
    assert await upload(history) == "no_new_records"
    assert len(sent) == 3


async def test_malformed_alarm_batch_isolated(nightscout, caplog):
    upload, sent, _ = nightscout
    caplog.set_level(logging.DEBUG, logger="custom_components.carelink")
    stamp = "2024-01-15T12:00:00+00:00"
    history = [
        {"type": "ALARM", "dateTime": SAMPLE, "faultId": 105.5},
        {"type": "ALERT", "dateTime": stamp, "faultId": "Sensor notice"},
    ]
    assert await upload(history) == "partial_failure"
    assert sent == [note(stamp, "Sensor notice")]
    assert "ALARM conversion failed" in caplog.text
    assert SAMPLE not in caplog.text
