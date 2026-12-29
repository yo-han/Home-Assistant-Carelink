"""Compare simulated 770G and 780G updates in a linked Home Assistant account."""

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

MODELS_770G = ("MMT-1880", "MMT-1881", "MMT-1882", "MMT-1890", "MMT-1891", "MMT-1892")
CONTROL_780G = "MMT-1884"


@pytest.fixture(params=["NL", "US"])
def country(request):
    return request.param


@pytest.fixture
def mock_token_data(mock_token_data, country):
    return links.us_login(mock_token_data) if country == "US" else mock_token_data


# Minute offsets from local midnight keep the phone and measurement clocks
# independent. The existing parser treats the Z-suffixed fields as wall time.
MIDNIGHT = datetime(2026, 1, 16)


def wall_time(minute):
    return (MIDNIGHT + timedelta(minutes=minute)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


def sample(minute, glucose, status="NO_ERROR_MESSAGE"):
    return {"timestamp": wall_time(minute), "sensorState": status, "sg": glucose}


def check_batteries(hass, entity_id, model):
    info = hass.states.get(entity_id("medical_device_model_number"))
    assert info.state == model
    support = info.attributes["feature_support"]
    assert support["pump_battery_level"] == support["pump_suspended"] == "supported"
    for key, level in (
        ("conduit_battery_status", "100"),
        ("sensor_battery_level", "80"),
    ):
        battery = hass.states.get(entity_id(key))
        if model == CONTROL_780G:
            assert support[key] == "supported"
            assert battery.state == level
            assert battery.attributes["device_class"] == "battery"
            assert battery.attributes["unit_of_measurement"] == "%"
        else:
            assert support[key] == "undetermined"
            assert battery.state == "unknown"
            assert "device_class" not in battery.attributes
            assert "unit_of_measurement" not in battery.attributes


@pytest.mark.parametrize("model", [*MODELS_770G, CONTROL_780G])
async def test_linked_770g_updates(tmp_path, household, monkeypatch, model, country):
    """Run the same assumed display schema and real readings blueprint for both pumps."""
    readings, responses, requests, sent, _ = household
    if country == "US":
        links.use_us_region(responses)
        zone, offset, host = "Eastern Standard Time", -5, "us-data.invalid"
    else:
        zone, offset, host = "W. Europe Standard Time", 1, "data.invalid"

    def utc(minute):
        return MIDNIGHT.replace(tzinfo=UTC) + timedelta(minutes=minute, hours=-offset)

    now = utc(-8)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    raw = readings[links.FIRST]
    first = sample(-10, 110)
    raw.update(
        clientTimeZoneName=zone,
        medicalDeviceFamily="NGP",
        medicalDeviceInformation={"modelNumber": model},
        pumpModelNumber=model,
        cgmInfo={"sensorType": "DURABLE"},
        lastConduitDateTime=wall_time(-8),
        sgs=[first],
        lastSGTrend="FLAT",
        pumpSuspended=False,
        pumpBatteryLevelPercent=75,
        conduitBatteryLevel=100,
        gstBatteryLevel=80,
    )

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
        coordinator = hass.data["carelink"][entry.entry_id]["people"]["1"]

        def state(key):
            return hass.states.get(entity_id(key)).state

        def check_reading(minute, glucose, mmol, trend, delta):
            assert datetime.fromisoformat(state("last_sg_timestamp")) == utc(minute)
            assert state("last_sg_mgdl") == str(glucose)
            assert float(state("last_sg_mmol")) == mmol
            assert state("last_sg_trend") == trend
            if delta is None:
                assert state("last_sg_delta") == "unknown"
            else:
                assert float(state("last_sg_delta")) == delta
            assert state("pump_suspended") == ("on" if raw["pumpSuspended"] else "off")
            assert state("pump_battery_level") == str(raw["pumpBatteryLevelPercent"])
            assert state("reading_delayed") == "off"
            check_batteries(hass, entity_id, model)

        async def poll(minute, *expected):
            nonlocal now
            now = utc(minute)
            await coordinator.async_refresh()
            await asyncio.sleep(0)
            await hass.async_block_till_done()
            assert events == list(expected)
            events.clear()

        check_reading(-10, 110, 6.11, "FLAT", None)
        # A newer measurement can have exactly the same glucose value.
        second = sample(-5, 110)
        raw.update(lastConduitDateTime=wall_time(-3), sgs=[first, second])
        await poll(-3, "test_reading")
        check_reading(-5, 110, 6.11, "FLAT", 0)

        # A cached summary lags behind a shuffled, overlapping history.
        third = sample(0, 120)
        raw.update(
            lastConduitDateTime=wall_time(2),
            sgs=[second, third, first, sample(1, 0, "WARM_UP")],
            lastSG=second,
            lastSGTrend="UP",
            pumpSuspended=True,
            pumpBatteryLevelPercent=74,
        )
        await poll(2, "test_reading")
        check_reading(0, 120, 6.66, "UP", 10)
        last = state("last_sg_timestamp")
        await poll(14)
        assert state("reading_delayed") == "off"
        await poll(15, "test_delay")
        assert state("reading_delayed") == "on"
        assert state("last_sg_timestamp") == last
        assert state("last_sg_mgdl") == "120"

        display = responses["/display/message"]
        responses["/display/message"] = 503
        await poll(16)
        for key in (
            "last_sg_mgdl",
            "last_sg_timestamp",
            "reading_delayed",
            "medical_device_model_number",
        ):
            assert state(key) == "unavailable"

        # Only the phone reconnects. A newer summary alone cannot clear the delay.
        responses["/display/message"] = display
        raw.update(lastConduitDateTime=wall_time(17), lastSG=sample(15, 130))
        await poll(17)
        assert datetime.fromisoformat(state("last_update_timestamp")) == utc(17)
        assert state("last_sg_timestamp") == last
        assert state("last_sg_mgdl") == "120"
        assert state("reading_delayed") == "on"
        check_batteries(hass, entity_id, model)

        # A newer sample is already 15 minutes old when it arrives.
        backfill = sample(5, 118)
        raw.update(lastConduitDateTime=wall_time(20), sgs=[backfill, third])
        await poll(20, "test_reading")
        assert datetime.fromisoformat(state("last_sg_timestamp")) == utc(5)
        assert state("last_sg_mgdl") == "118"
        assert state("reading_delayed") == "on"

        raw.update(
            lastConduitDateTime=wall_time(22),
            sgs=[backfill, sample(20, 115)],
            lastSGTrend="DOWN",
            pumpSuspended=False,
            pumpBatteryLevelPercent=73,
        )
        await poll(22, "test_reading", "test_recovery")
        check_reading(20, 115, 6.38, "DOWN", -3)
        await poll(23)

        # Live entities expire two hours after the last phone report (minute 22).
        await poll(35, "test_delay")
        await poll(141)
        assert state("last_sg_mgdl") == "115"
        check_batteries(hass, entity_id, model)
        await poll(142)
        for key in (
            "last_sg_mgdl",
            "last_sg_trend",
            "pump_suspended",
            "pump_battery_level",
        ):
            assert state(key) == "unavailable"
        assert datetime.fromisoformat(state("last_sg_timestamp")) == utc(20)
        assert state("reading_delayed") == "on"

        displays = [r for path, r in requests if path == "/display/message"]
        assert len(displays) == 13
        for request in displays:
            assert request.method == "POST"
            assert request.url.host == host
            body = json.loads(request.content)
            assert body["role"] == "carepartner"
            assert body["patientId"] == links.FIRST
        assert not sent
