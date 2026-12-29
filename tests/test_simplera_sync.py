"""Replay synthetic 780G and Simplera Sync replies through HA and mock Nightscout."""

import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

import pytest
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import trigger
from homeassistant.setup import async_setup_component

from . import test_multiple_links as links
from .blueprints import running_blueprint
from .test_alerts_blueprint import SOURCES

service = links.service
household = links.household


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


def check_glucose(pump, glucose, mmol, trend, direction):
    stamp = pump.raw["sgs"][0]["timestamp"]
    for key, value, unit in (
        ("last_sg_mgdl", glucose, "mg/dL"),
        ("last_sg_mmol", mmol, "mmol/L"),
    ):
        state = pump.state(key)
        assert float(state.state) == value
        assert state.attributes["unit_of_measurement"] == unit
    assert pump.state("last_sg_timestamp").state == stamp
    assert pump.state("last_sg_trend").state == trend
    (reading,) = pump.uploads("entries")
    assert reading["sgv"] == glucose
    assert reading["dateString"] == stamp
    assert reading["direction"] == direction


async def test_sensor_change_and_resumption(pump):
    """Only accepted readings advance glucose time or reach Nightscout."""
    raw = pump.raw
    check_glucose(pump, 111, 6.16, "FLAT", "Flat")
    assert pump.state("sensor_battery_level").state == "unknown"
    previous = raw["sgs"][0]
    start = datetime.fromisoformat(previous["timestamp"])
    stamp = (start + timedelta(minutes=1)).isoformat()
    raw.update(lastConduitDateTime=stamp, lastSGTrend="UP")
    current = dict(previous, sg=120, timestamp=stamp)
    raw["sgs"] = [current, previous]
    await pump.poll()
    check_glucose(pump, 120, 6.66, "UP", "SingleUp")

    stamp = (start + timedelta(minutes=2)).isoformat()
    invalid = dict(
        current, timestamp=stamp, sg=150, sensorState="CHANGE_SENSOR", previous=current
    )
    raw.update(lastConduitDateTime=stamp, sgs=[invalid, current], lastSGTrend=None)
    await pump.poll()
    assert pump.state("last_sg_timestamp").state == current["timestamp"]
    assert pump.state("last_sg_mgdl").state == "120"
    assert not pump.uploads("entries")

    raw.pop("cgmInfo")
    for state in ("WARM_UP", "UNRECOGNISED", None):
        raw["sgs"] = [dict(invalid, sensorState=state)]
        await pump.poll()
        for key in (
            "last_sg_mgdl",
            "last_sg_mmol",
            "last_sg_timestamp",
            "reading_delayed",
        ):
            assert pump.state(key).state == "unknown"
        assert not pump.uploads("entries")
        assert pump.state("sensor_battery_level").state == "unknown"
        assert pump.state("pump_battery_level").state == "75"

    stamp = (start + timedelta(minutes=3)).isoformat()
    raw.update(
        cgmInfo={"sensorType": "DISPOSABLE"},
        lastConduitDateTime=stamp,
        sgs=[dict(current, sg=100, timestamp=stamp)],
        lastSGTrend="DOWN",
    )
    await pump.poll()
    check_glucose(pump, 100, 5.55, "DOWN", "SingleDown")


@pytest.mark.parametrize(
    ("code", "message", "note"),
    [
        ("Sensor notice", "Sensor notice", "Sensor notice"),
        (820, "BC_MESSAGE_BASAL_STARTED", "BASAL_STARTED"),
        (
            "817",
            "BC_SID_SG_APPROACH_HIGH_LIMIT_CHECK_BG",
            "SG_APPROACH_HIGH_LIMIT_CHECK_BG",
        ),
    ],
)
async def test_alarm_and_clear(pump, code, message, note):
    """One HA alert on activation and one Nightscout note on clearing."""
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
    stamp = pump.raw["lastConduitDateTime"]
    pump.raw["lastAlarm"] = {"GUID": "new", "faultId": code, "dateTime": stamp}
    cleared = [{"dateTime": stamp, "referenceGUID": "previous"}]
    pump.raw["notificationHistory"] = {"clearedNotifications": cleared}
    await pump.poll()
    assert events == ["test_notification"]
    for key in ("last_alarm", "active_notification"):
        alarm = pump.state(key)
        assert alarm.state == stamp
        assert alarm.attributes["faultId"] == code
        assert alarm.attributes["messageId"] == message
    assert not pump.uploads("treatments")

    cleared.append(
        {"dateTime": stamp, "referenceGUID": "new", "type": "ALARM", "faultId": code}
    )
    await pump.poll()
    assert pump.state("active_notification").state == "unknown"
    (treatment,) = pump.uploads("treatments")
    assert treatment["eventType"] == "Note"
    assert treatment["notes"] == note
    await pump.poll()
    assert not pump.uploads("treatments")
    assert events == ["test_notification"]


async def test_transmitter_battery_after_sensor_switch(pump):
    start = datetime.fromisoformat(pump.raw["lastConduitDateTime"])
    for kind in ("DISPOSABLE", "DURABLE", "DISPOSABLE"):
        pump.raw["cgmInfo"]["sensorType"] = kind
        pump.raw["gstBatteryLevel"] = 19
        if kind == "DURABLE":
            stamp = (start + timedelta(minutes=1)).isoformat()
            pump.raw.update(lastConduitDateTime=stamp, lastSGTrend="UP")
            pump.raw["sgs"][0].update(sg=120, timestamp=stamp)
        await pump.poll()
        sensor = pump.state("sensor_battery_level")
        if kind == "DURABLE":
            check_glucose(pump, 120, 6.66, "UP", "SingleUp")
            assert sensor.state == "19"
            assert sensor.attributes["device_class"] == "battery"
            assert sensor.attributes["unit_of_measurement"] == "%"
        else:
            assert sensor.state == "unknown"
            assert "device_class" not in sensor.attributes
            assert "unit_of_measurement" not in sensor.attributes
        assert pump.state("conduit_battery_status").state == "100"
        (status,) = pump.uploads("devicestatus")
        assert status["pump"]["battery"] == {"percent": 75}


async def test_transmitter_battery_trigger(pump):
    """Exercise the native threshold trigger on Core versions that provide it."""
    pytest.importorskip("homeassistant.components.battery.trigger")
    assert await async_setup_component(pump.hass, "battery", {})
    sensor = pump.row("sensor_battery_level")
    config = await trigger.async_validate_trigger_config(
        pump.hass,
        [
            {
                "platform": "battery.level_crossed_threshold",
                "target": {"device_id": [sensor.device_id]},
                "options": {
                    "behavior": "each",
                    "threshold": {"type": "below", "value": {"number": 20}},
                },
            }
        ],
    )
    hits = []

    async def record(variables, context=None):
        hits.append(variables["trigger"]["entity_id"])

    detach = await trigger.async_initialize_triggers(
        pump.hass,
        config,
        record,
        "automation",
        "Transmitter battery",
        logging.getLogger(__name__).log,
    )
    assert detach is not None
    try:
        for kind in ("DISPOSABLE", "DURABLE", "DISPOSABLE"):
            hits.clear()
            pump.raw["cgmInfo"]["sensorType"] = kind
            for value in (20, 19):
                pump.raw["gstBatteryLevel"] = value
                await pump.poll()
            assert hits == ([sensor.entity_id] if kind == "DURABLE" else [])
    finally:
        detach()
