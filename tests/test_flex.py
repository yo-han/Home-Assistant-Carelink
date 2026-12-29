"""Exercise a Flex switch with synthetic data. Neither pairing is field verified."""

import json
import logging
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import pytest
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util

from . import test_multiple_links as links
from .blueprints import running_blueprint
from .pump_780g import Pump, battery_events, check_glucose

service = links.service
household = links.household
FLEX = "MMT-8062"


@pytest.fixture(params=["NL", "US"], ids=["EU-Simplera-Sync", "US-Instinct"])
def country(request):
    # Only the regional routing is known. Assume the existing display schema
    # for both disposable sensors until actual comparisons are available.
    return request.param


@pytest.fixture
def mock_token_data(mock_token_data, country):
    return links.us_login(mock_token_data) if country == "US" else mock_token_data


@pytest.fixture
async def pump(tmp_path, household, country):
    readings, responses, requests, sent, _ = household
    if country == "US":
        links.use_us_region(responses)
    for person, model in ((links.FIRST, "MMT-1884"), (links.SECOND, "MMT-1885")):
        readings[person].update(
            medicalDeviceFamily="NGP",
            medicalDeviceInformation={"modelNumber": model},
            pumpModelNumber=model,
            cgmInfo={"sensorType": "DURABLE"},
            markers=[],
        )
    async with running_blueprint(tmp_path, "readings", links.SOURCES) as hass:
        entry = await links.install(hass)
        await links.add_second(hass, entry)
        sent.clear()
        yield Pump(hass, entry, readings[links.FIRST], sent)
        displays = [r for path, r in requests if path == "/display/message"]
        host = "us-data.invalid" if country == "US" else "data.invalid"
        assert {r.url.host for r in displays} == {host}
        assert {json.loads(r.content)["patientId"] for r in displays} == {
            links.FIRST,
            links.SECOND,
        }


def switch_to_flex(raw):
    raw.update(
        pumpModelNumber=FLEX,
        medicalDeviceInformation={"modelNumber": FLEX},
        cgmInfo={"sensorType": "DISPOSABLE"},
    )
    raw.pop("medicalDeviceFamily")


def measure(raw, now, glucose, trend):
    stamp = now.isoformat()
    raw.update(
        lastConduitDateTime=stamp,
        lastSGTrend=trend,
        sgs=[{"sg": glucose, "timestamp": stamp, "sensorState": "NO_ERROR_MESSAGE"}],
        activeInsulin={"amount": 1.25, "datetime": stamp},
        reservoirRemainingUnits=45,
        pumpSuspended=True,
    )


async def test_flex_battery_sources(pump):
    """Only an explicit pump percentage can supply a Flex battery level."""
    raw = pump.raw
    switch_to_flex(raw)
    raw.update(pumpBatteryLevelTime=42, pumpBatteryIconSelection=3)
    raw.pop("pumpBatteryLevelPercent")

    async def check(expected):
        await pump.poll()
        battery = pump.state("pump_battery_level")
        assert battery.attributes["device_class"] == "battery"
        assert battery.attributes["unit_of_measurement"] == "%"
        (status,) = pump.uploads("devicestatus")
        if expected is None:
            assert battery.state == "unknown"
            assert "battery" not in status["pump"]
        else:
            assert float(battery.state) == expected
            assert status["pump"]["battery"] == {"percent": expected}
        for key in ("conduit_battery_status", "sensor_battery_level"):
            source = pump.state(key)
            assert source.state == "unknown"
            assert "unit_of_measurement" not in source.attributes
            assert "device_class" not in source.attributes
            assert "state_class" not in source.attributes

    await check(None)
    raw["pumpBatteryLevelPercent"] = 100
    await check(100)
    raw["conduitBatteryLevel"] = 0
    await check(100)
    raw["gstBatteryLevel"] = 0
    await check(100)
    raw["pumpBatteryLevelPercent"] = 0
    raw.update(conduitBatteryLevel=100, gstBatteryLevel=80)
    await check(0)
    # Even familiar family and sensor labels cannot establish Flex support.
    raw["medicalDeviceFamily"] = "NGP"
    for kind in ("MMT-5120", "OEM", "DISPOSABLE", "DURABLE"):
        raw["cgmInfo"]["sensorType"] = kind
        raw["pumpBatteryLevelPercent"] = 19.5
        await check(19.5)
    for invalid in (-1, 101, 255, None, False, "20", "low"):
        raw["pumpBatteryLevelPercent"] = invalid
        await check(None)
    raw["pumpBatteryLevelPercent"] = 42
    await check(42)
    del raw["pumpBatteryLevelPercent"]
    await check(None)


async def test_flex_battery_threshold(pump):
    """Keep the native HA trigger attached across a change of pump."""
    raw = pump.raw
    battery = pump.row("pump_battery_level")
    phone = pump.row("conduit_battery_status")
    transmitter = pump.row("sensor_battery_level")
    async with battery_events(pump.hass, battery.device_id) as hits:
        # Positive controls on a recognised 780G with a rechargeable transmitter.
        for field, row in (
            ("conduitBatteryLevel", phone),
            ("gstBatteryLevel", transmitter),
        ):
            raw[field] = 19
            await pump.poll()
            assert hits == [row.entity_id]
            hits.clear()
            raw[field] = 100
            await pump.poll()

        switch_to_flex(raw)
        raw.update(
            conduitBatteryLevel=19, gstBatteryLevel=19, pumpBatteryLevelPercent=20
        )
        await pump.poll()
        assert hits == []
        for invalid in (-1, 255, "low", None):
            for value in (20, invalid, 19):
                raw["pumpBatteryLevelPercent"] = value
                await pump.poll()
                assert hits == []

        for low in (19, 0):
            hits.clear()
            for value in (100, 20, low, low):
                raw["pumpBatteryLevelPercent"] = value
                await pump.poll()
                assert hits == ([battery.entity_id] if value < 20 else [])


async def test_switch_and_reload(pump, monkeypatch):
    hass, entry, raw = pump.hass, pump.entry, pump.raw
    devices = dr.async_get(hass)
    first = pump.row("last_sg_mgdl").device_id
    second = links.sample(hass, entry, "2")
    assert first != second.device_id
    assert devices.async_get(first).model == "MMT-1884"
    disabled = pump.row("sensor_duration_hours")
    er.async_get(hass).async_update_entity(
        disabled.entity_id, disabled_by=er.RegistryEntryDisabler.USER
    )

    def identity():
        return {
            row.entity_id: (row.id, row.unique_id, row.device_id, row.disabled_by)
            for row in links.owned(hass, entry)
        }

    original = identity()
    assert len(original) == 96
    settings = deepcopy(dict(entry.data))
    switch_to_flex(raw)
    now = datetime.now(UTC).replace(microsecond=0)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    for reading in (
        (111, 6.16, "FLAT", "Flat"),
        (120, 6.66, "UP", "SingleUp"),
        (100, 5.55, "DOWN", "SingleDown"),
    ):
        measure(raw, now, reading[0], reading[2])
        await pump.poll()
        check_glucose(pump, *reading)
        assert pump.state("reading_delayed").state == "off"
        assert pump.state("active_insulin").state == "1.25"
        assert float(pump.state("reservoir_remaining_units").state) == 45
        assert pump.state("pump_suspended").state == "on"
        (status,) = pump.uploads("devicestatus")
        assert status == {
            "device": FLEX,
            "created_at": now.isoformat(),
            "pump": {
                "status": {"status": "OK", "suspended": True},
                "battery": {"percent": 75},
                "reservoir": 45,
                "iob": {"bolusiob": 1.25},
            },
        }
        assert [path for path, _, _ in pump.sent] == [
            "/Family/api/v1/devicestatus",
            "/Family/api/v1/entries",
        ]
        now += timedelta(minutes=5)

    def check_devices():
        assert identity() == original
        assert entry.data == settings
        assert devices.async_get(first).model == FLEX
        assert devices.async_get(second.device_id).model == "MMT-1885"
        assert hass.states.is_state(second.entity_id, "222")
        assert pump.state("medical_device_model_number").state == FLEX
        assert pump.state("last_sg_mgdl").state == "100"
        assert pump.state("conduit_battery_status").state == "unknown"
        assert pump.state("sensor_battery_level").state == "unknown"
        features = pump.state("medical_device_model_number").attributes[
            "feature_support"
        ]
        assert features["conduit_battery_status"] == "undetermined"
        assert features["sensor_battery_level"] == "unsupported"
        assert (
            features["pump_battery_level"] == features["pump_suspended"] == "supported"
        )
        other = links.sample(hass, entry, "2", "medical_device_model_number")
        flags = hass.states.get(other.entity_id).attributes["feature_support"]
        assert (
            flags["conduit_battery_status"]
            == flags["sensor_battery_level"]
            == "supported"
        )

    check_devices()
    pump.sent.clear()
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    check_devices()
    assert hass.states.get(disabled.entity_id) is None
    assert [path for path, _, _ in pump.sent] == ["/Family/api/v1/devicestatus"]


async def test_conflicting_person_stops_before_parsing(pump, household):
    _, responses, _, _, _ = household
    switch_to_flex(pump.raw)
    now = datetime.now(UTC).replace(microsecond=0)
    measure(pump.raw, now, 120, "UP")
    display = responses["/display/message"]
    for outer, inner in ((links.SECOND, links.FIRST), (links.FIRST, links.SECOND)):
        responses["/display/message"] = {
            "patientId": outer,
            "patientData": dict(pump.raw, patientUsername=inner),
        }
        with patch("custom_components.carelink.parse_data") as parse:
            coordinator = await pump.refresh()
            parse.assert_not_called()
        assert not coordinator.last_update_success
        assert pump.state("last_sg_mgdl").state == "unavailable"
        assert not pump.sent
    responses["/display/message"] = display
    await pump.poll()
    check_glucose(pump, 120, 6.66, "UP", "SingleUp")


async def test_old_empty_unsupported_and_recovered_readings(pump, monkeypatch):
    raw = pump.raw
    switch_to_flex(raw)
    now = datetime.now(UTC).replace(microsecond=0)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    measure(raw, now, 120, "UP")
    await pump.poll()
    check_glucose(pump, 120, 6.66, "UP", "SingleUp")
    sample = raw["sgs"][0]
    now += timedelta(minutes=16)
    raw["lastConduitDateTime"] = now.isoformat()
    await pump.poll()
    assert pump.state("last_update_timestamp").state == now.isoformat()
    assert pump.state("last_sg_timestamp").state == sample["timestamp"]
    assert pump.state("reading_delayed").state == "on"
    assert not pump.uploads("entries")
    for readings in (
        [],
        [dict(sample, timestamp=now.isoformat(), sensorState="UNKNOWN")],
        [dict(sample, timestamp=now.isoformat(), sg=None)],
        [dict(sample, timestamp=now.isoformat(), sg=True)],
        [dict(sample, timestamp=None)],
    ):
        raw["sgs"] = readings
        await pump.poll()
        for key in (
            "last_sg_timestamp",
            "last_sg_mgdl",
            "last_sg_mmol",
            "last_sg_trend",
            "reading_delayed",
        ):
            assert pump.state(key).state == "unknown"
        assert not pump.uploads("entries")
    measure(raw, now, 100, "DOWN")
    raw["sgs"].append(dict(sample, timestamp="invalid"))
    await pump.poll()
    assert pump.state("reading_delayed").state == "off"
    check_glucose(pump, 100, 5.55, "DOWN", "SingleDown")


@pytest.mark.parametrize("incomplete", [None, "2026-12-30", "20261230"])
async def test_incomplete_sample_cannot_clear_delay_at_midnight(
    pump, monkeypatch, incomplete
):
    now = datetime(2026, 12, 30, 0, 3, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    raw = pump.raw
    switch_to_flex(raw)
    measure(raw, now - timedelta(minutes=21), 120, "UP")
    raw["lastConduitDateTime"] = now.isoformat()
    sample = raw["sgs"][0]
    raw["sgs"].append(
        None if incomplete is None else dict(sample, sg=125, timestamp=incomplete)
    )
    await pump.poll()
    check_glucose(pump, 120, 6.66, "UP", "SingleUp")
    assert pump.state("reading_delayed").state == "on"

    # An explicit midnight reading is valid, including after a date-only row.
    measure(raw, now.replace(minute=0), 100, "DOWN")
    await pump.poll()
    check_glucose(pump, 100, 5.55, "DOWN", "SingleDown")
    assert pump.state("reading_delayed").state == "off"


async def test_ambiguous_model_skips_only_device_status(pump):
    raw = pump.raw
    raw["pumpModelNumber"] = FLEX
    now = datetime.now(UTC).replace(microsecond=0)
    measure(raw, now, 120, "UP")
    coordinator = await pump.refresh()
    assert coordinator.last_update_success
    assert pump.state("medical_device_model_number").state == "unknown"
    assert not pump.uploads("devicestatus")
    assert coordinator.nightscout_status == "partial_failure"
    check_glucose(pump, 120, 6.66, "UP", "SingleUp")

    del raw["medicalDeviceInformation"]
    await pump.poll()
    assert pump.state("medical_device_model_number").state == FLEX
    (status,) = pump.uploads("devicestatus")
    assert status["device"] == FLEX
    assert not pump.uploads("entries")


async def test_no_empty_pump_status(pump):
    switch_to_flex(pump.raw)
    for key in (
        "systemStatusMessage",
        "pumpSuspended",
        "reservoirRemainingUnits",
        "pumpBatteryLevelPercent",
        "activeInsulin",
    ):
        pump.raw.pop(key)
    pump.raw["sgs"][0]["timestamp"] = (
        datetime.now(UTC).replace(microsecond=0).isoformat()
    )
    coordinator = await pump.refresh()
    assert coordinator.last_update_success
    assert not pump.uploads("devicestatus")
    check_glucose(pump, 111, 6.16, "FLAT", "Flat")
    earlier = (
        datetime.fromisoformat(pump.raw["lastConduitDateTime"]) - timedelta(minutes=5)
    ).isoformat()
    pump.raw["activeInsulin"] = {"amount": "1.25", "datetime": earlier}
    await pump.poll()
    assert pump.uploads("devicestatus") == [
        {"device": FLEX, "created_at": earlier, "pump": {"iob": {"bolusiob": 1.25}}}
    ]


async def test_bad_optional_fields_leave_glucose_intact(pump, caplog):
    caplog.set_level(logging.DEBUG, logger="custom_components.carelink")
    raw = pump.raw
    switch_to_flex(raw)
    measure(raw, datetime.now(UTC).replace(microsecond=0), 120, "UP")
    raw.update(
        reservoirAmount=-1,
        reservoirLevelPercent=101,
        systemStatusMessage={"unexpected": "omit-me"},
        activeInsulin={"amount": 1.25, "datetime": "private-invalid-time"},
    )
    await pump.poll()
    check_glucose(pump, 120, 6.66, "UP", "SingleUp")
    for key in ("active_insulin", "reservoir_amount", "reservoir_level"):
        assert pump.state(key).state == "unknown"
    (status,) = pump.uploads("devicestatus")
    assert status["pump"]["status"] == {"suspended": True}
    assert status["pump"]["reservoir"] == 45
    assert "iob" not in status["pump"]
    for private in ("omit-me", "private-invalid-time"):
        assert private not in caplog.text
        assert private not in str(pump.sent)


async def test_missing_and_invalid_pump_values(pump):
    raw = pump.raw
    switch_to_flex(raw)
    measure(raw, datetime.now(UTC).replace(microsecond=0), 120, "UP")
    for key in ("pumpSuspended", "reservoirRemainingUnits", "activeInsulin"):
        raw.pop(key)
    for fields in (
        {},
        {
            "pumpSuspended": "false",
            "reservoirRemainingUnits": -1,
            "activeInsulin": {"amount": True},
        },
        {
            "pumpSuspended": 0,
            "reservoirRemainingUnits": False,
            "activeInsulin": {"amount": "invalid"},
        },
        {
            "pumpSuspended": None,
            "reservoirRemainingUnits": "unknown",
            "activeInsulin": "unknown",
        },
        {
            "pumpSuspended": [],
            "reservoirRemainingUnits": "NaN",
            "activeInsulin": {"amount": 1, "datetime": True},
        },
    ):
        raw.update(fields)
        await pump.poll()
        for key in ("pump_suspended", "reservoir_remaining_units", "active_insulin"):
            assert pump.state(key).state == "unknown"
        assert pump.state("last_sg_mgdl").state == "120"
        (status,) = pump.uploads("devicestatus")
        assert status["pump"] == {
            "status": {"status": "OK"},
            "battery": {"percent": 75},
        }

    raw.update(
        pumpSuspended=False, reservoirRemainingUnits=0, activeInsulin={"amount": 0}
    )
    await pump.poll()
    assert pump.state("pump_suspended").state == "off"
    assert float(pump.state("reservoir_remaining_units").state) == 0
    assert float(pump.state("active_insulin").state) == 0
    (status,) = pump.uploads("devicestatus")
    assert status["pump"]["status"]["suspended"] is False
    assert status["pump"]["reservoir"] == 0
    assert status["pump"]["iob"] == {"bolusiob": 0}
