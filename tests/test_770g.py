"""Exercise repeated updates with synthetic 770G data in Home Assistant."""

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from . import test_multiple_links as links
from .blueprints import running_blueprint
from .test_entity_registry import account
from .test_readings_blueprint import ACTIONS, SOURCES, observe

service = links.service
household = links.household


@pytest.mark.parametrize(
    "model",
    ["MMT-1880", "MMT-1881", "MMT-1882", "MMT-1890", "MMT-1891", "MMT-1892"],
)
async def test_linked_770g_updates(tmp_path, household, monkeypatch, model):
    """Track measurement time independently of poll success and phone activity."""
    readings, responses, requests, sent, _ = household
    raw = readings[links.FIRST]
    raw.update(
        medicalDeviceFamily="NGP",
        medicalDeviceInformation={"modelNumber": model},
        pumpModelNumber=model,
        cgmInfo={"sensorType": "DURABLE"},
    )
    now = datetime.now(UTC).replace(microsecond=0)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)

    def measure(glucose, trend, suspended, battery):
        raw["lastConduitDateTime"] = now.isoformat()
        raw["sgs"][0].update(sg=glucose, timestamp=now.isoformat())
        raw.update(
            lastSGTrend=trend, pumpSuspended=suspended, pumpBatteryLevelPercent=battery
        )

    measure(110, "FLAT", False, 75)
    async with running_blueprint(tmp_path, "readings", SOURCES | ACTIONS) as hass:
        entry = account(links.FIRST)
        await hass.config_entries.async_add(entry)
        await hass.async_block_till_done()

        def entity_id(key):
            return links.sample(hass, entry, "1", key).entity_id

        for key, source in (
            ("last_sg_timestamp", "timestamp"),
            ("reading_delayed", "delay"),
        ):
            er.async_get(hass).async_update_entity(
                entity_id(key), new_entity_id=SOURCES[source]
            )
        await asyncio.sleep(0)
        await hass.async_block_till_done()
        events = []
        observe(hass, events)

        def state(key):
            return hass.states.get(entity_id(key)).state

        def check_reading():
            assert state("medical_device_model_number") == model
            assert state("last_sg_timestamp") == raw["sgs"][0]["timestamp"]
            assert state("last_sg_mgdl") == str(raw["sgs"][0]["sg"])
            assert state("last_sg_trend") == raw["lastSGTrend"]
            assert state("pump_suspended") == ("on" if raw["pumpSuspended"] else "off")
            assert state("pump_battery_level") == str(raw["pumpBatteryLevelPercent"])
            assert state("reading_delayed") == "off"
            for key in ("conduit_battery_status", "sensor_battery_level"):
                assert state(key) == "unknown"

        coordinator = hass.data["carelink"][entry.entry_id]["people"]["1"]

        async def poll():
            await coordinator.async_refresh()
            await asyncio.sleep(0)
            await hass.async_block_till_done()

        check_reading()
        # A newer measurement can have exactly the same glucose value.
        for reading in ((110, "FLAT", False, 75), (120, "UP", True, 74)):
            now += timedelta(minutes=5)
            measure(*reading)
            await poll()
            check_reading()
            assert events == ["test_reading"]
            events.clear()

        last = state("last_sg_timestamp")
        now += timedelta(minutes=15)
        await poll()
        assert state("last_sg_timestamp") == last
        assert state("reading_delayed") == "on"
        assert events == ["test_delay"]

        display = responses["/display/message"]
        responses["/display/message"] = 503
        await poll()
        for key in ("last_sg_mgdl", "last_sg_timestamp", "reading_delayed"):
            assert state(key) == "unavailable"
        assert events == ["test_delay"]

        # The phone reconnects before the next glucose measurement arrives.
        responses["/display/message"] = display
        raw["lastConduitDateTime"] = now.isoformat()
        await poll()
        assert state("last_update_timestamp") == now.isoformat()
        assert state("last_sg_timestamp") == last
        assert state("reading_delayed") == "on"
        assert events == ["test_delay"]

        now += timedelta(minutes=5)
        measure(115, "DOWN", False, 73)
        await poll()
        check_reading()
        assert events == ["test_delay", "test_reading", "test_recovery"]
        people = [
            json.loads(request.content)["patientId"]
            for path, request in requests
            if path == "/display/message"
        ]
        assert people == [links.FIRST] * 7
        assert not sent
