"""Replay US care partner scenarios. The live Instinct format is unconfirmed."""

import json
from datetime import datetime, timedelta

import httpx
import pytest
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from custom_components.carelink import repair_id

from . import test_multiple_links as links
from .pump_780g import check_glucose, linked_780g, observe_notifications
from .test_recovery import token_with_payload

service = links.service
household = links.household
DISPLAY = "/display/message"
LINKS = "/links/patients"


@pytest.fixture
def mock_token_data(mock_token_data):
    return {
        **mock_token_data,
        "access_token": token_with_payload(
            exp=9999999999,
            token_details={"country": "US", "preferred_username": "partner"},
        ),
    }


@pytest.fixture
async def pump(tmp_path, household, sensor_type):
    _, responses, _, _, _ = household
    discovery = responses["discovery"]
    discovery["supportedCountries"].append({"US": {"region": "US"}})
    discovery["CP"].append(
        {
            **discovery["CP"][0],
            "region": "US",
            "baseUrlCareLink": "https://us-links.invalid",
            "baseUrlCumulus": "https://us-data.invalid",
        }
    )
    responses["/users/me"] = {"role": "CARE_PARTNER"}
    async with linked_780g(tmp_path, household, sensor_type) as pump:
        yield pump


@pytest.fixture
def sensor_type():
    # A disposable sensor is a test assumption, not an observed Instinct payload.
    return "DISPOSABLE"


def check_requests(requests, count):
    paths = [path for path, _ in requests]
    assert "/token" not in paths
    assert "/users/me" in paths and LINKS in paths
    assert paths.count(DISPLAY) == count
    for path, request in requests:
        if path in ("/users/me", LINKS):
            assert request.url.host == "us-links.invalid"
        if path == DISPLAY:
            assert request.url.host == "us-data.invalid"
            assert request.method == "POST"
            assert json.loads(request.content) == {
                "username": "partner",
                "role": "carepartner",
                "patientId": links.FIRST,
                "appVersion": "3.8",
                "os": "android",
            }


@pytest.mark.parametrize("sensor_type", ["DISPOSABLE", "DURABLE"])
async def test_two_updates_after_stale_reading(
    pump, household, sensor_type, monkeypatch
):
    """Keep the pump and client fixed while varying only the transmitter format."""
    raw = pump.raw
    check_glucose(pump, 111, 6.16, "FLAT", "Flat")
    start = raw["lastConduitDateTime"]
    now = datetime.fromisoformat(start) + timedelta(minutes=16)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    raw.update(lastConduitDateTime=now.isoformat(), gstBatteryLevel=80)
    await pump.poll()
    assert pump.state("last_update_timestamp").state == now.isoformat()
    assert pump.state("last_sg_timestamp").state == start
    assert pump.state("reading_delayed").state == "on"
    assert not pump.uploads("entries")

    # A new sample can have the same value as the previous one.
    for reading in ((111, 6.16, "FLAT", "Flat"), (120, 6.66, "UP", "SingleUp")):
        now += timedelta(minutes=5)
        raw.update(lastConduitDateTime=now.isoformat(), lastSGTrend=reading[2])
        raw["sgs"][0].update(sg=reading[0], timestamp=now.isoformat())
        await pump.poll()
        check_glucose(pump, *reading)
        assert pump.state("reading_delayed").state == "off"
        assert pump.state("medical_device_model_number").state == "MMT-1884"
        assert pump.state("pump_battery_level").state == "75"
        assert pump.state("conduit_battery_status").state == "100"
        transmitter = pump.state("sensor_battery_level")
        if sensor_type == "DURABLE":
            assert transmitter.state == "80"
            assert transmitter.attributes["unit_of_measurement"] == "%"
        else:
            assert transmitter.state == "unknown"
            assert "unit_of_measurement" not in transmitter.attributes
        (status,) = pump.uploads("devicestatus")
        assert status["pump"]["battery"] == {"percent": 75}

    raw["sgs"][0].update(sensorState="WARM_UP", sg=150)
    await pump.poll()
    for key in ("last_sg_mgdl", "last_sg_mmol", "last_sg_timestamp", "reading_delayed"):
        assert pump.state(key).state == "unknown"
    assert not pump.uploads("entries")
    check_requests(household[2], 5)


@pytest.mark.parametrize(
    ("reply", "refresh", "measurement", "upload"),
    [
        (
            httpx.Response(206, json={"message": "Upgrade application"}),
            "failure",
            "unavailable",
            "no_new_records",
        ),
        ({"patientData": {}}, "success", "unknown", "failure"),
    ],
)
async def test_recovery_without_duplicates(
    pump, household, reply, refresh, measurement, upload
):
    _, responses, requests, _, _ = household
    display = responses[DISPLAY]
    events = await observe_notifications(pump)
    stamp = pump.raw["lastConduitDateTime"]
    alarm = {"GUID": "new", "faultId": 820, "dateTime": stamp}
    cleared = [{"dateTime": stamp, "referenceGUID": "previous"}]
    pump.raw.update(
        lastAlarm=alarm, notificationHistory={"clearedNotifications": cleared}
    )
    await pump.poll()
    assert events == ["test_notification"]
    assert not pump.uploads("entries") and not pump.uploads("treatments")

    responses[DISPLAY] = reply
    await pump.refresh()
    assert pump.state("refresh_status").state == refresh
    assert pump.state("last_sg_timestamp").state == measurement
    assert pump.state("nightscout_status").state == upload
    assert not pump.sent

    responses[DISPLAY] = display
    await pump.poll()
    assert pump.state("last_sg_timestamp").state == stamp
    assert pump.state("active_notification").state == stamp
    assert events == ["test_notification"]
    assert len(pump.sent) == 1  # Only the regular device status.

    cleared.append(
        {"dateTime": stamp, "referenceGUID": "new", "type": "ALARM", "faultId": 820}
    )
    fresh = (datetime.fromisoformat(stamp) + timedelta(minutes=1)).isoformat()
    pump.raw.update(lastConduitDateTime=fresh, lastSGTrend="UP")
    pump.raw["sgs"][0].update(sg=120, timestamp=fresh)
    await pump.poll()
    check_glucose(pump, 120, 6.66, "UP", "SingleUp")
    (note,) = pump.uploads("treatments")
    assert note["eventType"] == "Note"
    assert note["notes"] == "BASAL_STARTED"
    await pump.poll()
    assert len(pump.sent) == 1
    assert events == ["test_notification"]
    check_requests(requests, 6)


@pytest.mark.parametrize(
    ("endpoint", "response", "error"),
    [
        (LINKS, links.active(links.SECOND), "Restore the selected link"),
        (DISPLAY, 503, "CareLink is unavailable"),
        (DISPLAY, httpx.Response(200, content=b""), "CareLink is unavailable"),
        (
            DISPLAY,
            {"patientData": {"averageSG": "invalid"}},
            "Invalid CareLink response",
        ),
    ],
)
async def test_failure_stage_and_recovery(pump, household, endpoint, response, error):
    _, responses, requests, _, _ = household
    good = responses[endpoint]
    responses[endpoint] = response
    coordinator = await pump.refresh()
    assert not coordinator.last_update_success
    assert str(coordinator.last_exception).startswith(error)
    assert requests[-1][0] == endpoint
    assert pump.state("last_sg_mgdl").state == "unavailable"
    assert not pump.sent
    registry = ir.async_get(pump.hass)
    issue = repair_id("link", pump.entry.entry_id)
    assert (registry.async_get_issue("carelink", issue) is not None) == (
        endpoint == LINKS
    )

    responses[endpoint] = good
    stamp = datetime.fromisoformat(pump.raw["lastConduitDateTime"]) + timedelta(
        minutes=1
    )
    pump.raw.update(lastConduitDateTime=stamp.isoformat(), lastSGTrend="DOWN")
    pump.raw["sgs"][0].update(sg=100, timestamp=stamp.isoformat())
    await pump.poll()
    check_glucose(pump, 100, 5.55, "DOWN", "SingleDown")
    assert registry.async_get_issue("carelink", issue) is None
    check_requests(requests, 2 if endpoint == LINKS else 3)
