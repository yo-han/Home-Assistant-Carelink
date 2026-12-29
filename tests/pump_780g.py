"""Shared 780G simulation with real HA alerts and mock Nightscout uploads."""

import logging
from contextlib import asynccontextmanager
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

    async def refresh(self):
        self.sent.clear()
        coordinator = self.hass.data["carelink"][self.entry.entry_id]["people"]["1"]
        await coordinator.async_refresh()
        await self.hass.async_block_till_done()
        return coordinator

    async def poll(self):
        coordinator = await self.refresh()
        assert coordinator.last_update_success
        assert coordinator.nightscout_status in ("success", "no_new_records")
        assert self.uploads("devicestatus")


@asynccontextmanager
async def linked_780g(tmp_path, household, sensor_type="DISPOSABLE"):
    readings, _, _, sent, _ = household
    raw = readings[links.FIRST]
    stamp = (datetime.now(UTC) - timedelta(minutes=3)).isoformat(timespec="seconds")
    raw["sgs"][0]["timestamp"] = stamp
    raw.update(
        lastConduitDateTime=stamp,
        medicalDeviceFamily="NGP",
        medicalDeviceInformation={"modelNumber": "MMT-1884"},
        pumpModelNumber="MMT-1884",
        cgmInfo={"sensorType": sensor_type},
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


@asynccontextmanager
async def battery_events(hass, device_id):
    """Observe all batteries crossing below 20% on one HA device."""
    pytest.importorskip("homeassistant.components.battery.trigger")
    assert await async_setup_component(hass, "battery", {})
    config = await trigger.async_validate_trigger_config(
        hass,
        [
            {
                "platform": "battery.level_crossed_threshold",
                "target": {"device_id": [device_id]},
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
        hass,
        config,
        record,
        "automation",
        "CareLink battery",
        logging.getLogger(__name__).log,
    )
    assert detach is not None
    try:
        yield hits
    finally:
        detach()
