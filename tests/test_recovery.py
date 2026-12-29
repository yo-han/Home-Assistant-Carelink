"""Exercise login and polling with real HA coordination and simulated HTTP."""

import asyncio
import base64
import inspect
import json
import logging
import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from homeassistant.config_entries import ConfigEntries, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import device_registry, entity_registry, update_coordinator
from homeassistant.helpers.entity_platform import EntityPlatform
from homeassistant.helpers.update_coordinator import UpdateFailed
from homeassistant.util import dt as dt_util

from custom_components.carelink import (
    CarelinkCoordinator,
    api,
    binary_sensor,
    config_flow,
    const,
    create_client,
    repair_id,
    sensor,
)
from custom_components.carelink.api import CARELINK_CONFIG_URL


def token_with_payload(**payload):
    encoded = (
        base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    )
    return f"test.{encoded}.test"


@pytest.fixture
async def service(tmp_path, mock_token_data, mock_recent_data):
    """Provide one session with replaceable responses at each step."""
    (tmp_path / "carelink_logindata.json").write_text(json.dumps(mock_token_data))
    client = create_client({"patientId": "selected"}, str(tmp_path), "sample")
    responses = {
        "discovery": {
            "supportedCountries": [{"NL": {"region": "EU"}}],
            "CP": [
                {
                    "region": "EU",
                    "UseSSOConfiguration": "MAGConfiguration",
                    "MAGConfiguration": "https://config.invalid/sso",
                    "baseUrlCareLink": "https://cp.invalid",
                    "baseUrlCumulus": "https://data.invalid",
                }
            ],
        },
        "/sso": {
            "server": {"hostname": "identity.invalid", "port": 443, "prefix": ""},
            "system_endpoints": {"token_endpoint_path": "/token"},
        },
        "/users/me": {"role": "CARE_PARTNER_OUS"},
        "/links/patients": [{"status": "ACTIVE", "username": "selected"}],
        "/display/message": {"patientData": mock_recent_data},
        "/token": mock_token_data,
    }
    requests = []

    def respond(request):
        key = (
            "discovery" if str(request.url) == CARELINK_CONFIG_URL else request.url.path
        )
        requests.append((key, request))
        result = responses[key]
        if callable(result):
            result = result(request)
        if isinstance(result, Exception):
            raise result
        if isinstance(result, httpx.Response):
            return result
        if isinstance(result, int):
            return httpx.Response(result)
        return httpx.Response(200, json=result)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        client._async_client = http
        yield client, responses, requests


@pytest.fixture
async def coordinator(service, tmp_path):
    client, _, _ = service
    hass = HomeAssistant(str(tmp_path))
    entry = MagicMock(
        entry_id="sample", data={}, state=ConfigEntryState.SETUP_IN_PROGRESS
    )
    hass.data[const.DOMAIN] = {
        entry.entry_id: {const.CLIENT: client, const.UPLOADER: {"1": AsyncMock()}}
    }
    coordinator = CarelinkCoordinator(hass, entry, timedelta(seconds=60))
    hass.data[const.DOMAIN][entry.entry_id][const.COORDINATOR] = coordinator
    yield coordinator
    await coordinator.async_shutdown()


@pytest.mark.parametrize(
    ("endpoint", "fault"),
    [
        ("discovery", 503),
        ("/sso", 503),
        (
            "/sso",
            {"server": {"hostname": "identity.invalid", "port": 443, "prefix": ""}},
        ),
        ("/users/me", 503),
        ("/users/me", httpx.ReadTimeout("sample")),
        ("/users/me", {}),
        ("/links/patients", 503),
        ("/links/patients", []),
        ("/links/patients", [{"status": "INACTIVE", "username": "other"}]),
        ("/links/patients", [{"status": "ACTIVE", "username": ""}]),
        ("/display/message", 503),
    ],
)
async def test_setup_retry(coordinator, service, endpoint, fault):
    """Failed setup must defer both platforms and the first upload."""
    _, responses, requests = service
    good = responses[endpoint]
    responses[endpoint] = fault
    with pytest.raises(ConfigEntryNotReady) as failure:
        await coordinator.async_config_entry_first_refresh()
    assert isinstance(failure.value.__cause__, UpdateFailed)
    assert requests[-1][0] == endpoint
    assert coordinator.refresh_status == "failure"
    assert coordinator.nightscout_status == "not_run"
    coordinator.uploader.send_recent_data.assert_not_awaited()

    responses[endpoint] = good
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert coordinator.data["last_sg_mgdl"] == 120
    assert [path for path, _ in requests].count(endpoint) == 2
    assert json.loads(requests[-1][1].content)["patientId"] == "selected"
    coordinator.uploader.send_recent_data.assert_awaited_once()


@pytest.mark.parametrize(
    ("endpoint", "status"),
    [("/users/me", 401), ("/display/message", 403)],
)
async def test_rejected_token_is_renewed_once(coordinator, service, endpoint, status):
    _, responses, requests = service
    good = responses[endpoint]
    rotated = responses["/token"]["access_token"] + "-rotated"
    responses["/token"] = {**responses["/token"], "access_token": rotated}
    responses[endpoint] = status
    await coordinator.async_refresh()
    assert not coordinator.last_update_success
    coordinator.uploader.send_recent_data.assert_not_awaited()
    responses[endpoint] = good
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert [path for path, _ in requests].count("/token") == 1
    assert requests[-1][1].headers["authorization"] == "Bearer " + rotated
    for path, request in requests:
        if path in ("discovery", "/sso"):
            assert "authorization" not in request.headers
            assert "mag-identifier" not in request.headers


@pytest.fixture
async def binary_entities(coordinator, service, monkeypatch):
    """Attach the binary sensors to Home Assistant's state machine."""
    _, responses, _ = service
    responses["/display/message"]["patientData"]["clientTimeZoneName"] = "UTC"
    now = datetime(2024, 1, 15, 12, 1, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    await coordinator.async_refresh()
    hass = coordinator.hass
    platform = EntityPlatform(
        hass=hass,
        logger=logging.getLogger(__name__),
        domain="binary_sensor",
        platform_name=const.DOMAIN,
        platform=binary_sensor,
        scan_interval=coordinator.update_interval,
        entity_namespace=None,
    )
    platform.config_entry = coordinator.config_entry
    entities = []
    await binary_sensor.async_setup_entry(
        hass, coordinator.config_entry, entities.extend
    )
    attached = {}
    try:
        for entity in entities:
            entity.entity_id = f"binary_sensor.{entity.unique_id}"
            entity.add_to_platform_start(hass, platform, None)
            await entity.add_to_platform_finish()
            attached[entity.entity_description.key] = entity
        yield attached
    finally:
        for entity in attached.values():
            await entity.async_remove()


async def test_connectivity_states(coordinator, service, binary_entities):
    """A missing flag is distinct from a disconnection and a failed poll."""
    _, responses, _ = service
    endpoint = "/display/message"
    good = responses[endpoint]
    raw = good["patientData"]
    fields = {
        "pumpCommunicationState": const.BINARY_SENSOR_KEY_PUMP_COMM_STATE,
        "gstCommunicationState": const.BINARY_SENSOR_KEY_SENSOR_COMM_STATE,
        "conduitInRange": const.BINARY_SENSOR_KEY_CONDUIT_IN_RANGE,
        "conduitMedicalDeviceInRange": const.BINARY_SENSOR_KEY_CONDUIT_PUMP_IN_RANGE,
        "conduitSensorInRange": const.BINARY_SENSOR_KEY_CONDUIT_SENSOR_IN_RANGE,
    }

    def states():
        return {
            field: coordinator.hass.states.get(binary_entities[key].entity_id).state
            for field, key in fields.items()
        }

    connected = dict.fromkeys(fields, "on")
    assert states() == connected
    for field in fields:
        del raw[field]
        await coordinator.async_refresh()
        assert states() == {**connected, field: "unknown"}
        raw[field] = False
        await coordinator.async_refresh()
        assert states() == {**connected, field: "off"}
        raw[field] = True
        await coordinator.async_refresh()
        assert states() == connected

    responses[endpoint] = 503
    await coordinator.async_refresh()
    assert states() == dict.fromkeys(fields, "unavailable")
    responses[endpoint] = good
    await coordinator.async_refresh()
    assert states() == connected
    for invalid in (None, 0, 1, "false", "true"):
        raw.update(dict.fromkeys(fields, invalid))
        await coordinator.async_refresh()
        assert states() == dict.fromkeys(fields, "unknown")


async def test_pump_suspension(coordinator, service, binary_entities):
    """Only the current flag indicates suspension, even after an outage."""
    coordinator.uploader = None
    _, responses, _ = service
    endpoint = "/display/message"
    good = responses[endpoint]
    raw = good["patientData"]
    marker = {
        "type": "LOW_GLUCOSE_SUSPENDED",
        "timestamp": "2024-01-15T11:00:00.000Z",
        "reason": "sample",
    }
    raw["markers"] = [marker]
    entity = binary_entities["pump_suspended"]

    def current():
        return coordinator.hass.states.get(entity.entity_id)

    assert current().state == "unknown"
    for flag, state in ((False, "off"), (True, "on"), (False, "off")):
        raw["pumpSuspended"] = flag
        await coordinator.async_refresh()
        assert current().state == state
        changed = current().last_changed
        await coordinator.async_refresh()
        assert current().last_changed == changed
        assert coordinator.data["last_marker_low_glucose_suspend"] == datetime(
            2024, 1, 15, 11, tzinfo=UTC
        )
        assert coordinator.data["last_marker_low_glucose_suspend_attributes"] == marker

    for invalid in (None, 0, 1, "true", "false", {"private": "sample"}):
        raw["pumpSuspended"] = invalid
        await coordinator.async_refresh()
        assert current().state == "unknown"
        assert "sample" not in str(current().attributes)

    raw["pumpSuspended"] = True
    await coordinator.async_refresh()
    assert current().state == "on"
    responses[endpoint] = 503
    await coordinator.async_refresh()
    assert current().state == "unavailable"
    responses[endpoint] = good
    del raw["pumpSuspended"]
    await coordinator.async_refresh()
    assert current().state == "unknown"
    raw["pumpSuspended"] = False
    await coordinator.async_refresh()
    assert current().state == "off"


async def test_reading_delay_recovery(coordinator, service, monkeypatch):
    """A fresh connection can carry an old reading, even after recovery."""
    _, responses, requests = service
    endpoint = "/display/message"
    good = responses[endpoint]
    raw = good["patientData"]
    raw["clientTimeZoneName"] = "UTC"
    raw["lastConduitDateTime"] = "2024-01-15T14:01:00.000Z"
    now = datetime(2024, 1, 15, 14, 1, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    await coordinator.async_refresh()
    entities = []
    await binary_sensor.async_setup_entry(
        coordinator.hass, coordinator.config_entry, entities.extend
    )
    delayed = next(e for e in entities if e.device_class == "problem")
    assert delayed.available and delayed.is_on is True
    assert not delayed.extra_state_attributes
    assert coordinator.uploader.send_recent_data.await_args.args[0] == raw
    responses[endpoint] = 503
    await coordinator.async_refresh()
    assert not delayed.available
    responses[endpoint] = good
    await coordinator.async_refresh()
    assert delayed.available and delayed.is_on is True
    raw["sgs"][0]["timestamp"] = raw["lastConduitDateTime"]
    await coordinator.async_refresh()
    assert coordinator.data["last_sg_mgdl"] == 120
    assert delayed.is_on is False
    raw["sgs"] = []
    await coordinator.async_refresh()
    assert delayed.available and delayed.is_on is None
    assert [path for path, _ in requests].count(endpoint) == 5


@pytest.mark.parametrize(("minutes", "expected"), [(3, None), (6, 3)])
@pytest.mark.parametrize("succeeds", [True, False])
async def test_temp_target_ages_during_upload(
    coordinator, service, binary_entities, monkeypatch, minutes, expected, succeeds
):
    """Report the time remaining when HA receives the update, even after a timeout."""
    _, responses, _ = service
    raw = responses["/display/message"]["patientData"]
    raw["pumpBannerState"] = [{"type": "TEMP_TARGET", "timeRemaining": minutes}]
    entity = binary_entities["temp_target"]
    now = datetime(2024, 1, 15, 12, 2, 59, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)

    async def upload(*args):
        nonlocal now
        now += timedelta(seconds=2)
        if not succeeds:
            raise httpx.ReadTimeout("timeout")
        return const.NightscoutStatus.SUCCESS

    coordinator.uploader.send_recent_data.side_effect = upload
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert coordinator.nightscout_status == ("success" if succeeds else "failure")
    state = coordinator.hass.states.get(entity.entity_id)
    if expected is None:
        assert state.state == "unknown"
        assert "time_remaining" not in state.attributes
    else:
        assert state.state == "on"
        assert state.attributes["time_remaining"] == expected


async def test_temp_target_recovery(
    coordinator, service, binary_entities, monkeypatch, caplog
):
    """A repeated CareLink response cannot renew a temporary target."""
    caplog.set_level(logging.DEBUG)
    coordinator.uploader = None
    _, responses, _ = service
    endpoint = "/display/message"
    good = responses[endpoint]
    raw = good["patientData"]
    entity = binary_entities["temp_target"]
    now = datetime(2024, 1, 15, 12, 1, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)

    async def check(state, minutes=None):
        await coordinator.async_refresh()
        current = coordinator.hass.states.get(entity.entity_id)
        assert current.state == state
        if minutes is None:
            assert "time_remaining" not in current.attributes
        else:
            assert current.attributes["time_remaining"] == minutes
        assert "private-banner" not in str(current.attributes)
        assert "private-banner" not in caplog.text

    active = {"type": "TEMP_TARGET", "timeRemaining": 3, "notes": "private-banner"}
    raw["pumpBannerState"] = [active]
    await check("on", 2)
    responses[endpoint] = 503
    await check("unavailable")
    responses[endpoint] = good
    now += timedelta(minutes=1, seconds=59)
    await check("on", 1)
    now += timedelta(seconds=1)
    await check("unknown")
    raw["lastConduitDateTime"] = "2024-01-15T12:03:00.000Z"
    await check("on", 3)
    raw["pumpBannerState"] = []
    await check("off")
    del raw["pumpBannerState"]
    await check("unknown")
    del raw["lastConduitDateTime"]
    await check("unavailable")
    raw["lastConduitDateTime"] = "2024-01-15T12:03:00.000Z"
    raw["pumpBannerState"] = [active]
    await check("on", 3)
    binary_entities.pop("temp_target")
    await entity.async_remove()
    assert coordinator.hass.states.get(entity.entity_id) is None


async def test_temp_target_restart(coordinator, service, monkeypatch):
    """A new coordinator must rely exclusively on its first report."""
    _, responses, _ = service
    raw = responses["/display/message"]["patientData"]
    raw["clientTimeZoneName"] = "UTC"
    raw["pumpBannerState"] = [{"type": "TEMP_TARGET", "timeRemaining": 5}]
    now = datetime(2024, 1, 15, 12, 2, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    hass = coordinator.hass
    entry = coordinator.config_entry
    entry_data = hass.data[const.DOMAIN][entry.entry_id]
    del entry_data[const.UPLOADER]
    for expected in (True, None):
        fresh = CarelinkCoordinator(hass, entry, timedelta(seconds=60))
        entry_data[const.COORDINATOR] = fresh
        try:
            await fresh.async_config_entry_first_refresh()
            entities = []
            await binary_sensor.async_setup_entry(hass, entry, entities.extend)
            target = next(e for e in entities if e.translation_key == "temp_target")
            assert target.available
            assert target.is_on is expected
            assert target.extra_state_attributes == (
                {"time_remaining": 3} if expected else {}
            )
        finally:
            await fresh.async_shutdown()
        now += timedelta(minutes=5)


async def test_poll_recovery(coordinator, service):
    _, responses, _ = service
    await coordinator.async_refresh()
    assert coordinator.data["last_sg_mgdl"] == 120
    coordinator.uploader.send_recent_data.reset_mock()
    good = responses["/display/message"]
    responses["/display/message"] = 503
    await coordinator.async_refresh()
    assert not coordinator.last_update_success
    assert isinstance(coordinator.last_exception, UpdateFailed)
    assert coordinator.data["last_sg_mgdl"] == 120
    coordinator.uploader.send_recent_data.assert_not_awaited()

    good["patientData"]["sgs"][0]["sg"] = 125
    responses["/display/message"] = good
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert coordinator.data["last_sg_mgdl"] == 125
    coordinator.uploader.send_recent_data.assert_awaited_once()


@pytest.mark.parametrize(
    ("endpoint", "code", "reason"),
    [
        ("/users/me", 503, "cannot_connect"),
        ("/users/me", 401, "invalid_auth"),
        ("/links/patients", 401, "invalid_auth"),
    ],
)
async def test_setup_form_error(service, monkeypatch, endpoint, code, reason):
    client, responses, _ = service
    responses[endpoint] = code
    responses["/token"] = 400
    monkeypatch.setattr(config_flow, "create_client", lambda *args: client)
    flow = config_flow.ConfigFlow()
    flow.hass = MagicMock()
    assert await flow._validate({}) == {"base": reason}


@pytest.mark.parametrize("provider", ["mag", "flat", "auth0"])
async def test_expired_token_recovers_after_outage(
    provider, coordinator, service, mock_token_data, tmp_path
):
    """Cover both token-generator formats and older flat MAG discovery data."""
    _, responses, requests = service
    sso = responses["/sso"]
    if provider == "mag":
        sso["oauth"] = {"system_endpoints": sso.pop("system_endpoints")}
    if provider == "auth0":
        config = responses["discovery"]["CP"][0]
        config["UseSSOConfiguration"] = "Auth0Configuration"
        config["Auth0Configuration"] = config.pop("MAGConfiguration")
        sso.pop("server")
        sso["issuer"] = "https://identity.invalid/"

    expired = token_with_payload(
        exp=1000, token_details={"country": "NL", "preferred_username": "testuser"}
    )
    saved = {**mock_token_data, "access_token": expired}
    token_file = tmp_path / "carelink_logindata_sample.json"
    token_file.write_text(json.dumps(saved))
    responses["/token"] = 503
    await coordinator.async_refresh()
    assert not coordinator.last_update_success
    assert [path for path, _ in requests] == ["discovery", "/sso", "/token"]
    assert requests[-1][1].url.host == "identity.invalid"
    assert json.loads(token_file.read_text()) == saved
    coordinator.uploader.send_recent_data.assert_not_awaited()

    responses["/token"] = mock_token_data
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert json.loads(token_file.read_text()) == mock_token_data
    assert (
        requests[-1][1].headers["authorization"]
        == "Bearer " + mock_token_data["access_token"]
    )


async def test_new_login_revalidates_automatic_patient(
    coordinator, service, tmp_path, link_flow
):
    _, responses, requests = service
    await link_flow.async_step_shared({})
    config = (await link_flow.async_step_settings({"scan_interval": 60}))["data"]
    api.save_login_data(
        tmp_path / "carelink_logindata_sample.json", config.pop("login_data")
    )
    coordinator.client = create_client(config, str(tmp_path), "sample")
    await coordinator.async_refresh()
    assert json.loads(requests[-1][1].content)["patientId"] == "selected"
    coordinator.uploader.send_recent_data.reset_mock()
    shared = tmp_path / "carelink_logindata.json"
    shared.write_text(json.dumps({**responses["/token"], "refresh_token": "new"}))
    os.utime(tmp_path / "carelink_logindata_sample.json", (1000, 1000))
    responses["/links/patients"] = 503
    await coordinator.async_refresh()
    assert not coordinator.last_update_success
    assert requests[-1][0] == "/links/patients"
    coordinator.uploader.send_recent_data.assert_not_awaited()

    responses["/links/patients"] = [{"status": "ACTIVE", "username": "another"}]
    await coordinator.async_refresh()
    assert not coordinator.last_update_success
    assert requests[-1][0] == "/links/patients"
    coordinator.uploader.send_recent_data.assert_not_awaited()

    responses["/links/patients"].append({"status": "ACTIVE", "username": "selected"})
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert json.loads(requests[-1][1].content)["patientId"] == "selected"
    coordinator.uploader.send_recent_data.assert_awaited_once()


async def test_reconfigure_uses_renewed_entry_token(service, tmp_path, monkeypatch):
    client, _, requests = service
    assert await client.login()
    shared = tmp_path / "carelink_logindata.json"
    shared.write_text("{}")
    os.utime(shared, (1000, 1000))
    monkeypatch.setattr(
        type(client), "async_client", AsyncMock(return_value=client._async_client)
    )
    flow = config_flow.ConfigFlow()
    flow.hass = MagicMock()
    flow.hass.config.path.return_value = str(tmp_path)
    flow.context = {"entry_id": "sample"}
    entry = flow.hass.config_entries.async_get_entry.return_value
    entry.data = {"scan_interval": 90, "patientId": "selected"}
    entry.entry_id = "sample"
    save = MagicMock()
    monkeypatch.setattr(flow, "async_update_reload_and_abort", save)
    await flow.async_step_reconfigure({"scan_interval": 60})
    save.assert_called_once()
    assert requests[-1][0] == "/links/patients"


async def test_invalid_refresh_does_not_replace_credentials(
    coordinator, service, mock_token_data, tmp_path
):
    _, responses, requests = service
    token_file = tmp_path / "carelink_logindata_sample.json"
    good = responses["/users/me"]
    responses["/users/me"] = 401
    responses["/token"] = {
        "access_token": token_with_payload(exp=9999999999),
        "refresh_token": "unusable",
    }
    await coordinator.async_refresh()
    assert not coordinator.last_update_success
    assert requests[-1][0] == "/token"
    assert json.loads(token_file.read_text()) == mock_token_data
    responses["/users/me"] = good
    responses["/token"] = mock_token_data
    requests.clear()
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    paths = [path for path, _ in requests]
    assert paths.index("/token") < paths.index("/users/me")


async def test_live_reconfigure_does_not_rotate_tokens_in_a_second_client(
    coordinator, service, monkeypatch
):
    client, responses, requests = service
    await coordinator.async_refresh()
    initial_requests = len(requests)
    responses["/users/me"] = 401
    monkeypatch.setattr(
        type(client), "async_client", AsyncMock(return_value=client._async_client)
    )
    flow = config_flow.ConfigFlow()
    flow.hass = coordinator.hass
    flow.context = {"entry_id": "sample"}
    entry = MagicMock(entry_id="sample", data={"scan_interval": 90})
    monkeypatch.setattr(flow.hass, "config_entries", MagicMock())
    flow.hass.config_entries.async_get_entry.return_value = entry
    save = MagicMock()
    monkeypatch.setattr(flow, "async_update_reload_and_abort", save)
    await flow.async_step_reconfigure({"scan_interval": 60})
    assert len(requests) == initial_requests
    save.assert_called_once()


@pytest.fixture
def token_clock(tmp_path, mock_token_data, monkeypatch):
    """Issue a synthetic token and move time relative to its expiry."""
    expiry = datetime(2030, 1, 1, tzinfo=UTC)
    clock = MagicMock(wraps=datetime)
    monkeypatch.setattr(api, "datetime", clock)
    token = token_with_payload(
        exp=int(expiry.timestamp()),
        token_details={"country": "NL", "preferred_username": "testuser"},
    )
    saved = {**mock_token_data, "access_token": token}
    (tmp_path / "carelink_logindata_sample.json").write_text(json.dumps(saved))

    def seconds_left(seconds):
        clock.now.return_value = expiry - timedelta(seconds=seconds)

    seconds_left(3600)
    return seconds_left


@pytest.mark.parametrize("remaining", [1201, 1200, 1199, 900, 1, 0, -1])
async def test_proactive_refresh_outage(coordinator, service, token_clock, remaining):
    """An early renewal failure cannot interrupt a valid, accepted session."""
    _, responses, requests = service
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert coordinator.data["last_sg_mgdl"] == 120
    coordinator.uploader.send_recent_data.reset_mock()
    requests.clear()
    token_clock(remaining)
    good = responses["/token"]
    responses["/token"] = 503
    responses["/display/message"]["patientData"]["sgs"][0]["sg"] = 125
    await coordinator.async_refresh()
    paths = [path for path, _ in requests]
    assert paths.count("/token") == int(remaining < 1200)
    if remaining > 0:
        assert coordinator.last_update_success
        assert coordinator.data["last_sg_mgdl"] == 125
        assert paths[-1] == "/display/message"
        coordinator.uploader.send_recent_data.assert_awaited_once()
    else:
        assert not coordinator.last_update_success
        assert paths == ["/token"]
        coordinator.uploader.send_recent_data.assert_not_awaited()

    responses["/token"] = good
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert coordinator.data["last_sg_mgdl"] == 125


@pytest.mark.parametrize("status", [429, 503])
@pytest.mark.parametrize("setup", [True, False])
@pytest.mark.parametrize("delay", [120, 900])
async def test_retry_early_renewal_keeps_polling(
    coordinator, service, token_clock, status, setup, delay
):
    """Only back off the token endpoint while the current session still works."""
    _, responses, requests = service
    if not setup:
        await coordinator.async_refresh()
        coordinator.uploader.send_recent_data.reset_mock()
        requests.clear()
    token_clock(900)
    good = responses["/token"]
    responses["/token"] = httpx.Response(status, headers={"Retry-After": str(delay)})
    if setup:
        await coordinator.async_config_entry_first_refresh()
    else:
        await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert coordinator.data["last_sg_mgdl"] == 120
    token_clock(901 - delay)
    responses["/display/message"]["patientData"]["sgs"][0]["sg"] = 125
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert coordinator.data["last_sg_mgdl"] == 125
    assert coordinator.uploader.send_recent_data.await_count == 2
    assert [path for path, _ in requests].count("/token") == 1
    token_clock(900 - delay)
    responses["/token"] = good
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert [path for path, _ in requests].count("/token") == 2


@pytest.mark.parametrize("reject", ["immediate", "later", "expired"])
async def test_retry_renewal_becomes_required(
    coordinator, service, token_clock, reject
):
    """Do not reuse a rejected token or move the provider deadline on every poll."""
    _, responses, requests = service
    await coordinator.async_refresh()
    coordinator.uploader.send_recent_data.reset_mock()
    requests.clear()
    token_clock(90)
    good = responses["/token"]
    endpoint = "/display/message"
    data = responses[endpoint]
    responses["/token"] = httpx.Response(503, headers={"Retry-After": "120"})
    if reject == "immediate":
        responses[endpoint] = 401
    await coordinator.async_refresh()
    assert coordinator.last_update_success == (reject != "immediate")
    if (
        reject == "immediate"
        and "retry_after" in inspect.signature(UpdateFailed).parameters
    ):
        assert coordinator.last_exception.retry_after == 120

    requests.clear()
    coordinator.uploader.send_recent_data.reset_mock()
    if reject == "later":
        responses[endpoint] = 401
    token_clock(0 if reject == "expired" else 60)
    await coordinator.async_refresh()
    assert not coordinator.last_update_success
    assert isinstance(coordinator.last_exception, UpdateFailed)
    if "retry_after" in inspect.signature(UpdateFailed).parameters:
        assert coordinator.last_exception.retry_after == (
            30 if reject == "expired" else 90
        )
    coordinator.uploader.send_recent_data.assert_not_awaited()
    assert [path for path, _ in requests] == (
        ["/links/patients", endpoint] if reject == "later" else []
    )
    token_clock(-30)
    responses[endpoint] = data
    responses["/token"] = good
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert [path for path, _ in requests].count("/token") == 1
    coordinator.uploader.send_recent_data.assert_awaited_once()


async def test_proactive_refresh_at_setup(coordinator, service, token_clock):
    _, responses, requests = service
    token_clock(900)
    responses["/token"] = httpx.ReadTimeout("sample")
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert [path for path, _ in requests].count("/token") == 1
    assert coordinator.data["last_sg_mgdl"] == 120


async def test_token_expires_during_renewal(
    coordinator, service, token_clock, monkeypatch
):
    client, _, requests = service
    await coordinator.async_refresh()
    requests.clear()
    token_clock(1)
    post = client.post_async

    async def delayed(url, **kwargs):
        if url.endswith("/token"):
            token_clock(0)
            return httpx.Response(503)
        return await post(url, **kwargs)

    monkeypatch.setattr(client, "post_async", delayed)
    await coordinator.async_refresh()
    assert not coordinator.last_update_success
    assert not requests


async def test_rejected_token_cannot_fall_back(coordinator, service, token_clock):
    _, responses, requests = service
    await coordinator.async_refresh()
    token_clock(600)
    responses["/token"] = 503
    responses["/display/message"] = 401
    requests.clear()
    await coordinator.async_refresh()
    assert not coordinator.last_update_success
    assert [path for path, _ in requests] == [
        "/token",
        "/links/patients",
        "/display/message",
    ]
    requests.clear()
    await coordinator.async_refresh()
    assert not coordinator.last_update_success
    assert [path for path, _ in requests] == ["/token"]


@pytest.mark.parametrize("wizard", [True, False])
@pytest.mark.parametrize("endpoint", ["/users/me", "/links/patients"])
@pytest.mark.parametrize("second_status", [200, 401])
async def test_candidate_retries_once_after_authorized_renewal(
    wizard, endpoint, second_status, service, mock_token_data, tmp_path, monkeypatch
):
    """Use a renewed candidate now, keeping rejected credentials out of storage."""
    client, responses, requests = service
    saved = tmp_path / "carelink_logindata_sample.json"
    shared = tmp_path / "carelink_logindata.json"
    original = shared.read_bytes()
    if not wizard:
        saved.write_bytes(original)
        os.utime(saved, (1000, 1000))
    updated = {
        **mock_token_data,
        "access_token": mock_token_data["access_token"] + "-renewed",
        "refresh_token": "renewed",
    }
    responses["/token"] = updated
    valid = responses[endpoint]

    def require_new_token(request):
        if request.headers["authorization"] != "Bearer " + updated["access_token"]:
            return 401
        return valid if second_status == 200 else second_status

    responses[endpoint] = require_new_token
    if wizard:
        monkeypatch.setattr(
            type(client), "async_client", AsyncMock(return_value=client._async_client)
        )
        flow = config_flow.ConfigFlow()
        flow.hass = HomeAssistant(str(tmp_path))
        result = await flow.async_step_shared({})
        if second_status == 200:
            assert result["step_id"] == "settings"
            done = await flow.async_step_settings({"scan_interval": 60})
            assert done["data"]["login_data"] == updated
        else:
            assert result["errors"]["base"] == "cannot_connect"
        assert not saved.exists()
    elif second_status == 200:
        assert await client.login()
        assert json.loads(saved.read_text()) == updated
    else:
        with pytest.raises(api.CarelinkUnavailable):
            await client.login()
        assert saved.read_bytes() == original
    assert shared.read_bytes() == original
    paths = [path for path, _ in requests]
    assert paths.count("/token") == 1
    assert paths.count(endpoint) == 2
    if not wizard and second_status == 200:
        # The next poll verifies the link again without another renewal.
        assert await client.login()
        assert sum(path == "/token" for path, _ in requests) == 1


@pytest.mark.parametrize("source", ["upload", "manual", "shared"])
async def test_setup_validates_only_chosen_login_and_keeps_rotation_private(
    source, service, mock_token_data, tmp_path, monkeypatch
):
    from homeassistant.components.file_upload import FileUploadData

    client, responses, requests = service
    monkeypatch.setattr(
        type(client), "async_client", AsyncMock(return_value=client._async_client)
    )
    flow = config_flow.ConfigFlow()
    flow.hass = HomeAssistant(str(tmp_path))
    expired = token_with_payload(
        exp=1000, token_details={"country": "NL", "preferred_username": "testuser"}
    )
    data = {
        **mock_token_data,
        "access_token": expired,
        "refresh_token": "submitted",
        "extra": "discard",
    }
    shared = tmp_path / "carelink_logindata.json"
    shared.write_text(json.dumps(data if source == "shared" else mock_token_data))
    original = shared.read_bytes()
    active = tmp_path / "carelink_logindata_existing.json"
    active.write_text("untouched")
    if source == "upload":
        upload_id = "1234567890abcdef1234567890abcdef"
        files = FileUploadData(tmp_path, {upload_id: "logindata.json"})
        flow.hass.data["file_upload"] = files
        path = files.file_path(upload_id)
        path.parent.mkdir()
        path.write_text(json.dumps(data))
        form = await flow.async_step_upload({"file": upload_id})
        assert not path.parent.exists()
    elif source == "manual":
        form = await flow.async_step_manual(
            {
                "cl_token": expired,
                "cl_refresh_token": "submitted",
                "cl_client_id": data["client_id"],
                "cl_client_secret": data["client_secret"],
                "cl_mag_identifier": data["mag-identifier"],
            }
        )
    else:
        form = await flow.async_step_shared({})
    assert form["step_id"] == "settings"
    assert [path for path, _ in requests] == [
        "discovery",
        "/sso",
        "/token",
        "/users/me",
        "/links/patients",
    ]
    assert (
        requests[2][1].content
        == b"refresh_token=submitted&client_id=mock_client_id&grant_type=refresh_token&client_secret=mock_client_secret"
    )
    result = await flow.async_step_settings({"scan_interval": 60})
    assert result["data"]["login_data"] == responses["/token"]
    assert result["data"]["patient_key"]
    assert shared.read_bytes() == original
    assert active.read_text() == "untouched"


@pytest.mark.parametrize("source", ["manual", "upload", "shared", None])
@pytest.mark.parametrize("running", [True, False])
async def test_unrelated_shared_seed_never_replaces_selected_account(
    source, running, service, mock_token_data, tmp_path
):
    old_client, _, requests = service
    config = {"login_source": source} if source else {}
    client = create_client(config, str(tmp_path), "sample")
    client._async_client = old_client._async_client
    saved = tmp_path / "carelink_logindata_sample.json"
    saved.write_text(json.dumps(mock_token_data))
    if running:
        assert await client.login()
    other = token_with_payload(
        exp=9999999999, token_details={"country": "NL", "preferred_username": "another"}
    )
    (tmp_path / "carelink_logindata.json").write_text(
        json.dumps({**mock_token_data, "access_token": other})
    )
    os.utime(saved, (1000, 1000))
    assert await client.login()
    assert json.loads(saved.read_text()) == mock_token_data
    assert all(
        other not in request.headers.get("authorization", "") for _, request in requests
    )


async def test_legacy_manual_config_without_private_file_ignores_an_unrelated_account(
    service, mock_token_data, tmp_path
):
    old_client, _, requests = service
    other = token_with_payload(
        exp=9999999999, token_details={"country": "NL", "preferred_username": "another"}
    )
    shared = tmp_path / "carelink_logindata.json"
    shared.write_text(json.dumps({**mock_token_data, "access_token": other}))
    client = create_client(
        {
            "cl_token": mock_token_data["access_token"],
            "cl_client_id": "saved",
            "cl_refresh_token": "saved",
        },
        str(tmp_path),
        "sample",
    )
    client._async_client = old_client._async_client
    assert await client.login()
    assert (
        json.loads((tmp_path / "carelink_logindata_sample.json").read_text())[
            "client_id"
        ]
        == "saved"
    )
    assert all(
        other not in request.headers.get("authorization", "") for _, request in requests
    )


@pytest.mark.parametrize(
    "source,accepted",
    [("shared", True), (None, True), ("manual", False), ("upload", False)],
)
async def test_same_account_shared_renewal_respects_source_and_requires_login(
    source, accepted, service, mock_token_data, tmp_path
):
    """Apply a newer file only after validation on entries following that file."""
    original, responses, requests = service
    saved = tmp_path / "carelink_logindata_sample.json"
    shared = tmp_path / "carelink_logindata.json"
    saved.write_text(json.dumps(mock_token_data))
    client = create_client({"login_source": source}, str(tmp_path), "sample")
    client._async_client = original._async_client
    assert await client.login()
    requests.clear()
    fresh = {**mock_token_data, "refresh_token": "rotated"}
    shared.write_text(json.dumps({**fresh, "extra": "discard"}))
    os.utime(saved, (1000, 1000))
    responses["/users/me"] = 503
    if accepted:
        with pytest.raises(api.CarelinkUnavailable):
            await client.login()
    else:
        assert await client.login()
        assert [path for path, _ in requests] == ["/links/patients"]
    assert json.loads(saved.read_text()) == mock_token_data
    responses["/users/me"] = {"role": "CARE_PARTNER_OUS"}
    assert await client.login()
    assert json.loads(saved.read_text()) == (fresh if accepted else mock_token_data)
    assert json.loads(shared.read_text()) == {**fresh, "extra": "discard"}


async def test_legacy_config_uses_existing_private_file_before_obsolete_fields(
    service, mock_token_data, tmp_path
):
    original, _, _ = service
    saved = tmp_path / "carelink_logindata_sample.json"
    saved.write_text(json.dumps(mock_token_data))
    client = create_client(
        {"cl_token": " ", "cl_client_id": "obsolete", "cl_refresh_token": "unused"},
        str(tmp_path),
        "sample",
    )
    client._async_client = original._async_client
    assert await client.login()
    assert json.loads(saved.read_text()) == mock_token_data


@pytest.fixture
async def link_flow(service, tmp_path, monkeypatch):
    """Run the actual flow and API client against the synthetic CareLink service."""
    client, _, _ = service
    monkeypatch.setattr(
        type(client), "async_client", AsyncMock(return_value=client._async_client)
    )
    flow = config_flow.ConfigFlow()
    flow.hass = HomeAssistant(str(tmp_path))
    return flow


def active(*usernames):
    return [{"status": "ACTIVE", "username": name} for name in usernames]


async def test_multiple_links_require_choice_and_follow_it_after_restart(
    link_flow, service, caplog, tmp_path
):
    """No list position, free text, label, or stale selection can grant access."""
    import voluptuous as vol

    caplog.set_level(logging.DEBUG)
    _, responses, requests = service
    target = "follow-this@example.invalid"
    other = "other-person@example.invalid"
    profiles = active(other, target)
    responses["/links/patients"] = [
        {"status": "INACTIVE", "username": "not-available"},
        *profiles,
    ]
    form = await link_flow.async_step_shared({})
    assert form["step_id"] == "person"
    schema = form["data_schema"]
    with pytest.raises(vol.Invalid):
        schema({})
    with pytest.raises(vol.Invalid):
        schema({"patient_key": "unrelated"})
    selector = schema.schema["patient_key"]
    choices = {item["label"]: item["value"] for item in selector.config["options"]}
    assert choices.keys() == {other, target}
    responses["/links/patients"] = profiles[::-1]
    result = await link_flow.async_step_person(schema({"patient_key": choices[target]}))
    assert result["step_id"] == "settings"
    assert "/display/message" not in [path for path, _ in requests]
    saved = (await link_flow.async_step_settings({"scan_interval": 60}))["data"]
    assert saved["patient_key"] == choices[target]
    for order in (profiles, profiles[::-1]):
        responses["/links/patients"] = order
        restarted = create_client(json.loads(json.dumps(saved)), str(tmp_path), "test")
        assert await restarted.login()
        assert await restarted.get_recent_data()
        assert json.loads(requests[-1][1].content)["patientId"] == target
        await restarted.close()
    assert target not in json.dumps(saved) + caplog.text
    assert other not in json.dumps(saved) + caplog.text


async def test_single_active_link_persisted_without_prompt(
    link_flow, service, tmp_path
):
    _, responses, requests = service
    form = await link_flow.async_step_shared({})
    assert form["step_id"] == "settings"
    saved = (await link_flow.async_step_settings({"scan_interval": 60}))["data"]
    assert saved["patient_key"]
    responses["/links/patients"] = active("another", "selected")
    client = create_client(saved, str(tmp_path), "reloaded")
    assert await client.login()
    assert await client.get_recent_data()
    assert json.loads(requests[-1][1].content)["patientId"] == "selected"
    responses["/links/patients"] = active("another")
    with pytest.raises(api.CarelinkUnavailable):
        await client.login()
    assert await client.get_recent_data() is None
    assert requests[-1][0] == "/links/patients"


@pytest.mark.parametrize("role", ["PATIENT", "PATIENT_OUS"])
async def test_legacy_direct_account_with_own_username(
    role, link_flow, service, tmp_path, monkeypatch
):
    """The old form allowed a direct account to fill in its own username."""
    _, responses, requests = service
    responses["/users/me"] = {"role": role}
    original = {"scan_interval": 60, "patientId": "testuser"}
    upgraded = create_client(original, str(tmp_path), "my_entry")
    assert await upgraded.login()
    assert await upgraded.get_recent_data()
    request = json.loads(requests[-1][1].content)
    assert request["role"] == "patient" and request["username"] == "testuser"
    assert "patientId" not in request

    monkeypatch.setattr(link_flow.hass, "config_entries", MagicMock())
    entry = link_flow.hass.config_entries.async_get_entry.return_value
    entry.data = original
    entry.entry_id = "my_entry"
    link_flow.context = {"entry_id": entry.entry_id}
    save = MagicMock(return_value={"type": "abort", "reason": "reconfigure_successful"})
    monkeypatch.setattr(link_flow, "async_update_reload_and_abort", save)
    link_flow.hass.data[const.DOMAIN] = {entry.entry_id: {const.CLIENT: upgraded}}
    form = await link_flow.async_step_reconfigure()
    assert form["step_id"] == "reconfigure"
    settings = form["data_schema"]({})
    result = await link_flow.async_step_reconfigure(settings)
    assert result["reason"] == "reconfigure_successful"
    save.assert_called_once()
    assert "/links/patients" not in [path for path, _ in requests]


@pytest.mark.parametrize(
    "selection",
    [
        {"patientId": "TestUser"},
        {"patientId": "other"},
        {"patient_key": api.patient_key("testuser")},
        {"patientId": "testuser", "patient_key": api.patient_key("other")},
    ],
)
async def test_direct_account_never_adopts_a_partner_selection(
    selection, link_flow, service, tmp_path
):
    _, responses, requests = service
    responses["/users/me"] = {"role": "PATIENT"}
    client = create_client(selection, str(tmp_path), "my_entry")
    with pytest.raises(api.CarelinkLinkUnavailable):
        await client.login()
    assert requests[-1][0] == "/users/me"
    assert "/display/message" not in [path for path, _ in requests]


async def test_patient_account_skips_selection(link_flow, service, tmp_path):
    _, responses, requests = service
    responses["/users/me"] = {"role": "PATIENT"}
    assert (await link_flow.async_step_shared({}))["step_id"] == "settings"
    saved = (await link_flow.async_step_settings({"scan_interval": 60}))["data"]
    assert "patient_key" not in saved and "patientId" not in saved
    client = create_client(saved, str(tmp_path), "reloaded")
    assert await client.login()
    assert await client.get_recent_data()
    assert "/links/patients" not in [path for path, _ in requests]
    assert "patientId" not in json.loads(requests[-1][1].content)


async def test_absent_link_and_stale_choice_never_reach_settings(
    link_flow, service, caplog
):
    _, responses, requests = service
    responses["/links/patients"] = []
    error = await link_flow.async_step_shared({})
    assert error["errors"] == {"base": "no_active_links"}
    responses["/links/patients"] = active("temporary", "another")
    form = await link_flow.async_step_shared({})
    selector = form["data_schema"].schema["patient_key"]
    key = selector.config["options"][0]["value"]
    responses["/links/patients"] = active("replacement")
    error = await link_flow.async_step_person({"patient_key": key})
    assert error["errors"] == {"base": "link_unavailable"}
    assert requests[-1][0] == "/links/patients"
    assert "temporary" not in caplog.text
    link_flow.async_remove()
    assert not link_flow._pending and not link_flow._choices


@pytest.mark.parametrize("names", [("one",), ("one", "two")])
async def test_legacy_reconfiguration_confirms_before_any_upload(
    names, link_flow, service, tmp_path, monkeypatch, coordinator
):
    """Even a single remaining link need not belong to the previous person."""
    from homeassistant.helpers import issue_registry as ir

    _, responses, requests = service
    responses["/links/patients"] = active(*names)
    original = {
        "scan_interval": 75,
        "reading_delay_minutes": 10,
        "nightscout_url": "https://example.invalid",
        "nightscout_api": "private",
    }
    entry = coordinator.config_entry
    entry.data = original.copy()
    coordinator.client = create_client(entry.data, str(tmp_path), entry.entry_id)
    with pytest.raises(ConfigEntryNotReady):
        await coordinator.async_config_entry_first_refresh()
    assert requests[-1][0] == "/links/patients"
    coordinator.uploader.send_recent_data.assert_not_awaited()
    registry = ir.async_get(coordinator.hass)
    issue = registry.async_get_issue("carelink", repair_id("link", "sample"))
    assert "sample" not in issue.issue_id
    assert issue.translation_key == "confirm_link"
    assert issue.translation_placeholders is None
    monkeypatch.setattr(link_flow.hass, "config_entries", MagicMock())
    link_flow.hass.config_entries.async_get_entry.return_value = entry
    link_flow.context = {"entry_id": entry.entry_id}
    save = MagicMock()
    monkeypatch.setattr(link_flow, "async_update_reload_and_abort", save)
    form = await link_flow.async_step_reconfigure()
    assert form["step_id"] == "person"
    selector = form["data_schema"].schema["patient_key"]
    key = selector.config["options"][-1]["value"]
    settings = await link_flow.async_step_person({"patient_key": key})
    assert settings["step_id"] == "reconfigure"
    assert entry.data == original
    save.assert_not_called()
    nightscout = await link_flow.async_step_reconfigure(settings["data_schema"]({}))
    assert nightscout["step_id"] == "nightscout"
    await link_flow.async_step_nightscout({})
    saved = {**original, "patient_key": key}
    save.assert_called_once_with(entry, data=saved)
    assert "/display/message" not in [path for path, _ in requests]
    coordinator.client = create_client(saved, str(tmp_path), entry.entry_id)
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert json.loads(requests[-1][1].content)["patientId"] == names[-1]
    coordinator.uploader.send_recent_data.assert_awaited_once()
    assert registry.async_get_issue("carelink", repair_id("link", "sample")) is None


@pytest.mark.parametrize(
    "bad_links",
    [
        [],
        active("somebody-else"),
        active("selected", "selected"),
        [{"status": "INACTIVE", "username": "selected"}],
    ],
)
async def test_link_checked_before_each_upload_and_restored(
    bad_links, coordinator, service, caplog
):
    from homeassistant.helpers import issue_registry as ir

    caplog.set_level(logging.DEBUG)
    _, responses, requests = service
    responses["/links/patients"] = active("somebody-else", "selected")
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert json.loads(requests[-1][1].content)["patientId"] == "selected"
    coordinator.uploader.send_recent_data.reset_mock()
    requests.clear()
    responses["/links/patients"] = bad_links
    await coordinator.async_refresh()
    assert not coordinator.last_update_success
    assert [path for path, _ in requests] == ["/links/patients"]
    coordinator.uploader.send_recent_data.assert_not_awaited()
    registry = ir.async_get(coordinator.hass)
    issue = registry.async_get_issue("carelink", repair_id("link", "sample"))
    assert issue.translation_key == "link_unavailable"
    assert "somebody-else" not in str(issue) + caplog.text
    responses["/links/patients"] = active("selected", "somebody-else")
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert json.loads(requests[-1][1].content)["patientId"] == "selected"
    coordinator.uploader.send_recent_data.assert_awaited_once()
    assert registry.async_get_issue("carelink", repair_id("link", "sample")) is None


@pytest.mark.parametrize(
    ("role", "config", "expected"),
    [
        ("PATIENT", {}, "testuser"),
        ("PATIENT_OUS", {}, "testuser"),
        ("PATIENT", {"patientId": "testuser"}, "testuser"),
        ("PATIENT_OUS", {"patientId": "testuser"}, "testuser"),
        ("CARE_PARTNER", {"patientId": "selected"}, "selected"),
        ("CARE_PARTNER_OUS", {"patient_key": api.patient_key("selected")}, "selected"),
    ],
)
@pytest.mark.parametrize("field", ["patientId", "patientUsername"])
@pytest.mark.parametrize("nested", [False, True])
async def test_wrong_display_identity_never_uploaded(
    coordinator,
    service,
    mock_nightscout_uploader,
    tmp_path,
    role,
    config,
    expected,
    field,
    nested,
    caplog,
):
    """Reject inconsistent identities before processing and resume on a match."""
    original, responses, requests = service
    coordinator.client = create_client(config, str(tmp_path), "sample")
    coordinator.client._async_client = original._async_client
    coordinator.uploader = mock_nightscout_uploader
    responses["/users/me"] = {"role": role}
    message = responses["/display/message"]
    data = message["patientData"]
    data.update(
        clientTimeZoneName="UTC",
        conduitBatteryStatus="NORMAL",
        systemStatusMessage="NORMAL",
        pumpSuspended=False,
    )
    data["sgs"] = data["sgs"][:1]
    data["activeInsulin"]["datetime"] = data["lastConduitDateTime"]
    data["patientUsername"] = message["patientId"] = expected
    body = data if nested else message
    body[field] = "someone-else@example.invalid"
    posts = []

    def receive(request):
        posts.append(request.url.path)
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(receive)) as http:
        coordinator.uploader._async_client = http
        await coordinator.async_refresh()
        assert requests[-1][0] == "/display/message"
        assert not coordinator.last_update_success
        assert coordinator.data is None
        assert not posts
        assert body[field] not in caplog.text
        body[field] = expected
        await coordinator.async_refresh()
        assert coordinator.last_update_success
        assert coordinator.data
        assert posts == ["/api/v1/devicestatus", "/api/v1/entries"]


async def test_stale_reconfiguration_cannot_replace_a_confirmed_choice(
    link_flow, service, monkeypatch
):
    """Two tabs opened on an unconfirmed entry must not overwrite each other."""
    _, responses, _ = service
    responses["/links/patients"] = active("first", "second")
    monkeypatch.setattr(link_flow.hass, "config_entries", MagicMock())
    entry = link_flow.hass.config_entries.async_get_entry.return_value
    entry.data = {"scan_interval": 60}
    entry.entry_id = "sample"
    link_flow.context = {"entry_id": entry.entry_id}
    save = MagicMock()
    monkeypatch.setattr(link_flow, "async_update_reload_and_abort", save)
    prompt = await link_flow.async_step_reconfigure()
    choices = prompt["data_schema"].schema["patient_key"].config["options"]
    await link_flow.async_step_person({"patient_key": choices[0]["value"]})
    await link_flow.async_step_reconfigure(
        {"scan_interval": 90, "enable_nightscout": True}
    )
    entry.data = {**entry.data, "patient_key": choices[1]["value"]}
    monkeypatch.setattr(
        config_flow.NightscoutUploader, "reachServer", AsyncMock(return_value=True)
    )
    result = await link_flow.async_step_nightscout(
        {"nightscout_url": "https://example.invalid", "nightscout_api": "demo"}
    )
    assert result["reason"] == "selection_changed"
    save.assert_not_called()


async def test_no_nightscout_payload_for_removed_link(
    coordinator, service, mock_nightscout_uploader
):
    """Inspect actual outbound Nightscout requests, including device status."""
    _, responses, requests = service
    posts = []

    def receive(request):
        posts.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={})

    coordinator.uploader = mock_nightscout_uploader
    msg = responses["/display/message"]
    msg["patientId"] = "selected"
    data = msg["patientData"]
    data.update(
        clientTimeZoneName="UTC",
        conduitBatteryStatus="NORMAL",
        systemStatusMessage="NORMAL",
        pumpSuspended=False,
    )
    data["sgs"] = data["sgs"][:1]
    data["activeInsulin"]["datetime"] = data["lastConduitDateTime"]
    async with httpx.AsyncClient(transport=httpx.MockTransport(receive)) as http:
        coordinator.uploader._async_client = http
        responses["/links/patients"] = active("another")
        await coordinator.async_refresh()
        assert not coordinator.last_update_success
        assert requests[-1][0] == "/links/patients" and not posts
        responses["/links/patients"] = active("another", "selected")
        await coordinator.async_refresh()
        assert coordinator.last_update_success
        assert json.loads(requests[-1][1].content)["patientId"] == "selected"
        created = "2024-01-15T12:00:00+00:00"
        assert posts == [
            (
                "/api/v1/devicestatus",
                {
                    "device": "MMT-1780",
                    "created_at": created,
                    "pump": {
                        "battery": {"status": "NORMAL", "voltage": 100},
                        "status": {"status": "NORMAL", "suspended": False},
                        "reservoir": 50,
                        "iob": {"bolusiob": 2.5},
                    },
                },
            ),
            (
                "/api/v1/entries",
                {
                    "device": "Home Assistant Carelink",
                    "direction": "Flat",
                    "delta": "null",
                    "type": "sgv",
                    "sgv": 120.0,
                    "date": 1705320000000,
                    "dateString": created,
                    "noise": 1,
                },
            ),
        ]
        posts.clear()
        responses["/links/patients"] = active("another")
        await coordinator.async_refresh()
        assert not coordinator.last_update_success and not posts


async def test_restart_and_entry_removal_clear_only_the_saved_selection(
    link_flow, service, tmp_path, monkeypatch
):
    """Round-trip the actual Home Assistant entry store across new HA instances."""
    import inspect

    from homeassistant import config_entries, loader
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er

    from custom_components import carelink

    async def open_entries(hass):
        loader.async_setup(hass)
        hass.config_entries = config_entries.ConfigEntries(hass, {})
        await hass.config_entries.async_initialize()
        if hasattr(dr, "async_setup"):
            dr.async_setup(hass)
        await dr.async_load(hass)
        await er.async_load(hass)
        return hass.config_entries

    _, responses, requests = service
    responses["/links/patients"] = active("link-186@example.invalid")
    await link_flow.async_step_shared({})
    data = (await link_flow.async_step_settings({"scan_interval": 60}))["data"]
    key = data["patient_key"]
    entries = await open_entries(link_flow.hass)
    monkeypatch.setattr(entries, "async_setup", AsyncMock())
    credentials = data.pop("login_data")
    entry = config_entries.ConfigEntry(
        data=data,
        discovery_keys={},
        domain="carelink",
        minor_version=1,
        options={},
        source="user",
        title="Carelink",
        unique_id=None,
        version=1,
        **(
            {"subentries_data": ()}
            if "subentries_data"
            in inspect.signature(config_entries.ConfigEntry).parameters
            else {}
        ),
    )
    private = tmp_path / f"carelink_logindata_{entry.entry_id}.json"
    api.save_login_data(private, credentials)
    await entries.async_add(entry)
    await link_flow.hass.async_stop(force=True)
    store = tmp_path / ".storage" / "core.config_entries"
    assert (
        key in store.read_text() and "link-186@example.invalid" not in store.read_text()
    )

    restarted = HomeAssistant(str(tmp_path))
    entries = await open_entries(restarted)
    saved = entries.async_get_entry(entry.entry_id)
    responses["/links/patients"] = active("other", "link-186@example.invalid")
    client = create_client(saved.data, str(tmp_path), saved.entry_id)
    assert await client.login()
    assert await client.get_recent_data()
    assert (
        json.loads(requests[-1][1].content)["patientId"] == "link-186@example.invalid"
    )
    await client.close()
    integration = AsyncMock()
    integration.async_get_component.return_value = carelink
    monkeypatch.setattr(
        loader, "async_get_integration", AsyncMock(return_value=integration)
    )
    await entries.async_remove(saved.entry_id)
    await restarted.async_stop(force=True)
    assert not private.exists()
    assert key not in store.read_text()
    assert (tmp_path / "carelink_logindata.json").exists()


@pytest.mark.parametrize("status", [400, 403])
@pytest.mark.parametrize("setup", [True, False])
async def test_saved_grant_rejected(
    coordinator, service, token_clock, setup, status, caplog
):
    """Only OAuth rejection of a refresh grant can start a repair."""
    caplog.set_level(logging.DEBUG)
    _, responses, requests = service
    if setup:
        token_clock(0)
    else:
        await coordinator.async_refresh()
        assert coordinator.last_update_success
        coordinator.uploader.send_recent_data.reset_mock()
        responses["/display/message"] = 401
    marker = "denied-187@example.invalid"
    responses["/token"] = httpx.Response(
        status, json={"error": "invalid_grant", "error_description": marker}
    )
    if setup:
        with pytest.raises(ConfigEntryAuthFailed):
            await coordinator.async_config_entry_first_refresh()
    else:
        await coordinator.async_refresh()
        assert not coordinator.last_update_success
        assert isinstance(coordinator.last_exception, ConfigEntryAuthFailed)
        entry = coordinator.config_entry
        assert (
            entry.async_start_reauth_if_available.call_count
            + entry.async_start_reauth.call_count
        ) == 1
    assert [path for path, _ in requests].count("/token") == 1
    assert requests[-1][1].content == (
        b"refresh_token=mock_refresh_token&client_id=mock_client_id"
        b"&grant_type=refresh_token&client_secret=mock_client_secret"
    )
    assert requests[-1][1].url.host == "identity.invalid"
    coordinator.uploader.send_recent_data.assert_not_awaited()
    for value in (marker, "mock_refresh_token", "mock_client_secret"):
        assert value not in str(coordinator.last_exception) + caplog.text


@pytest.mark.parametrize(
    "fault",
    [
        httpx.ReadTimeout("offline"),
        httpx.Response(503, json={"error": "invalid_grant"}),
        *(
            httpx.Response(
                400,
                headers={"content-type": "application/json"},
                content=body,
            )
            for body in (
                b'{"error":"temporarily_unavailable","error":"invalid_grant"}',
                b'{"error":"invalid_grant","value":NaN}',
                b'{"error":"invalid_grant","value":Infinity}',
                b'{"error":"invalid_grant","value":-Infinity}',
            )
        ),
        httpx.Response(400, json=["invalid_grant"]),
        httpx.Response(400, json={"error": "invalid_grant", "error_description": []}),
        httpx.Response(400, json={"error": "invalid_grant", "error_uri": {}}),
        httpx.Response(400, text='{"error":"invalid_grant"}'),
        httpx.Response(400, json={"error": "invalid_client"}),
        httpx.Response(
            400, json={"error": "invalid_grant", "access_token": "unexpected"}
        ),
        httpx.Response(400, content=b'{"error":"invalid_grant"'),
        httpx.Response(401, json={"error": "invalid_grant"}),
        httpx.Response(403, json={"error_description": "invalid_grant"}),
        httpx.Response(403, json={"error": {"code": "invalid_grant"}}),
        httpx.Response(200, json={"error": "invalid_grant"}),
    ],
)
async def test_ambiguous_refresh_error_keeps_retrying(
    coordinator, service, token_clock, fault
):
    _, responses, _ = service
    token_clock(0)
    good = responses["/token"]
    responses["/token"] = fault
    with pytest.raises(ConfigEntryNotReady):
        await coordinator.async_config_entry_first_refresh()
    assert isinstance(coordinator.last_exception, UpdateFailed)
    coordinator.uploader.send_recent_data.assert_not_awaited()
    responses["/token"] = good
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert coordinator.data["last_sg_mgdl"] == 120


@pytest.mark.parametrize("redirect", [301, 302, 303, 307, 308])
async def test_reauth_requires_a_refresh_post(
    coordinator, service, token_clock, redirect
):
    """Only a rejection of the actual grant exchange can require a new login."""
    _, responses, requests = service
    token_clock(0)
    good = responses["/token"]
    responses["/token"] = httpx.Response(redirect, headers={"Location": "/redirected"})
    responses["/redirected"] = httpx.Response(400, json={"error": "invalid_grant"})
    preserved = redirect in (307, 308)
    with pytest.raises(ConfigEntryAuthFailed if preserved else ConfigEntryNotReady):
        await coordinator.async_config_entry_first_refresh()
    assert requests[-1][0] == "/redirected"
    target = requests[-1][1]
    coordinator.uploader.send_recent_data.assert_not_awaited()
    if preserved:
        assert target.method == "POST"
        assert target.content == requests[-2][1].content
    else:
        assert target.method == "GET" and not target.content
        responses["/token"] = good
        await coordinator.async_refresh()
        assert coordinator.last_update_success


@pytest.mark.parametrize(
    "changed", [{"refresh_token": "stale"}, {"client_id": "changed"}]
)
async def test_rejected_new_shared_grant_does_not_invalidate_saved_login(
    coordinator, service, tmp_path, mock_token_data, changed
):
    _, responses, requests = service
    await coordinator.async_refresh()
    target = tmp_path / "carelink_logindata_sample.json"
    shared = tmp_path / "carelink_logindata.json"
    replacement = {
        **mock_token_data,
        **changed,
        "access_token": token_with_payload(
            exp=1000, token_details={"country": "NL", "preferred_username": "testuser"}
        ),
    }
    shared.write_text(json.dumps(replacement))
    os.utime(target, (1000, 1000))
    responses["/token"] = httpx.Response(400, json={"error": "invalid_grant"})
    requests.clear()
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert [path for path, _ in requests].count("/token") == 1
    assert json.loads(target.read_text()) == mock_token_data
    assert json.loads(shared.read_text()) == replacement
    assert (
        requests[-1][1].headers["authorization"]
        == "Bearer " + mock_token_data["access_token"]
    )
    requests.clear()
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert [path for path, _ in requests] == ["/links/patients", "/display/message"]
    restored = {**mock_token_data, "refresh_token": "restored"}
    shared.write_text(json.dumps(restored))
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert json.loads(target.read_text()) == restored


async def test_simultaneous_refresh_uses_one_grant_exchange(
    service, mock_token_data, tmp_path, monkeypatch
):
    """Two overlapping validations of one rotating grant cannot invalidate each other."""
    original, _, requests = service
    monkeypatch.setattr(
        api.CarelinkClient,
        "async_client",
        AsyncMock(return_value=original._async_client),
    )
    started, release = asyncio.Event(), asyncio.Event()
    post = api.CarelinkClient.post_async
    calls = []

    async def delayed(self, url, **kwargs):
        calls.append(url)
        started.set()
        await release.wait()
        return await post(self, url, **kwargs)

    monkeypatch.setattr(api.CarelinkClient, "post_async", delayed)
    saved = {
        **mock_token_data,
        "access_token": token_with_payload(
            exp=1000, token_details={"country": "NL", "preferred_username": "testuser"}
        ),
    }
    clients = [
        create_client(
            {"login_data": saved, "patientId": "selected"}, str(tmp_path), name
        )
        for name in ("one", "two")
    ]
    first = asyncio.create_task(clients[0].login())
    await started.wait()
    second = asyncio.create_task(clients[1].login())
    await asyncio.sleep(0)
    release.set()
    assert await asyncio.gather(first, second) == [True, True]
    assert len(calls) == 1
    assert [path for path, _ in requests].count("/token") == 1
    assert all(c.login_data == mock_token_data for c in clients)


@pytest.fixture
async def reauth(link_flow, service, mock_token_data, monkeypatch, tmp_path):
    """A running entry with a revoked login, settings and a selected person."""
    flow = link_flow
    flow.context = {"source": "reauth", "entry_id": "sample"}
    monkeypatch.setattr(flow.hass, "config_entries", MagicMock())
    entry = flow.hass.config_entries.async_get_known_entry.return_value
    entry.title = "Demo"
    entry.update_listeners = []
    entry.entry_id = "sample"
    entry.state = ConfigEntryState.SETUP_IN_PROGRESS
    entry.data = {
        "cl_token": "legacy",
        "cl_refresh_token": "obsolete",
        "patient_key": api.patient_key("selected"),
        "scan_interval": 90,
        "reading_delay_minutes": 7,
        "nightscout_url": "https://example.invalid",
        "nightscout_api": "server-187",
    }
    private = tmp_path / "carelink_logindata_sample.json"
    api.save_login_data(private, {**mock_token_data, "refresh_token": "revoked"})
    flow.hass.data["carelink"] = {"sample": {}}

    def apply(entry, *, data, **kw):
        entry.data = data
        return True

    flow.hass.config_entries.async_update_entry.side_effect = apply
    return flow, entry, private


@pytest.mark.parametrize("source", ["manual", "upload", "shared"])
async def test_reauth_replaces_only_login_and_preserves_settings(
    reauth, service, mock_token_data, source, tmp_path, monkeypatch, caplog
):
    """Use the real handoff to setup after validating a live entry in isolation."""
    from homeassistant.components.file_upload import FileUploadData

    from custom_components import carelink
    from tests.test_config_flow import UPLOAD, serialize

    caplog.set_level(logging.DEBUG)
    flow, entry, private = reauth
    original = entry.data.copy()
    _, responses, requests = service
    menu = await flow.async_step_reauth(entry.data)
    assert menu["step_id"] == "reauth_confirm"
    assert menu["menu_options"] == ["shared", "upload", "manual"]
    assert not requests
    shared = tmp_path / "carelink_logindata.json"
    candidate = {**mock_token_data, "refresh_token": "new-187", "ignored": "unused"}
    responses["/links/patients"] = active("other", "selected")
    if source == "manual":
        result = await flow.async_step_manual(
            {
                "cl_token": candidate["access_token"],
                "cl_refresh_token": candidate["refresh_token"],
                "cl_client_id": candidate["client_id"],
                "cl_client_secret": candidate["client_secret"],
                "cl_mag_identifier": candidate["mag-identifier"],
            }
        )
    elif source == "upload":
        files = FileUploadData(tmp_path, {UPLOAD: "logindata.json"})
        flow.hass.data["file_upload"] = files
        path = files.file_path(UPLOAD)
        path.parent.mkdir()
        path.write_text(json.dumps(candidate))
        result = await flow.async_step_upload({"file": UPLOAD})
        assert not path.parent.exists()
    else:
        shared.write_text("{}")
        assert (await flow.async_step_shared({}))["errors"] == {"base": "invalid_file"}
        assert entry.data == original
        shared.write_text(json.dumps(candidate))
        result = await flow.async_step_shared({})
    assert result["type"] == "abort" and result["reason"] == "reauth_successful"
    assert [path for path, _ in requests] == [
        "discovery",
        "/sso",
        "/token",
        "/users/me",
        "/links/patients",
    ]
    assert requests[2][1].content == (
        b"refresh_token=new-187&client_id=mock_client_id&grant_type=refresh_token"
        b"&client_secret=mock_client_secret"
    )
    assert requests[2][1].headers["mag-identifier"] == "mock_mag_identifier"
    assert (
        requests[3][1].headers["authorization"]
        == "Bearer " + mock_token_data["access_token"]
    )
    flow.hass.config_entries.async_schedule_reload.assert_called_once_with("sample")
    flow.hass.config_entries.async_forward_entry_setups = AsyncMock()
    uploader = AsyncMock()
    monkeypatch.setattr(
        carelink, "NightscoutUploader", MagicMock(return_value=uploader)
    )
    monkeypatch.setattr(carelink, "async_migrate_entity_ids", MagicMock())
    assert await carelink.async_setup_entry(flow.hass, entry)
    assert entry.data == {
        "login_source": source,
        "patient_key": original["patient_key"],
        "scan_interval": 90,
        "reading_delay_minutes": 7,
        "nightscout_url": "https://example.invalid",
        "nightscout_api": "server-187",
    }
    assert json.loads(private.read_text()) == mock_token_data
    assert json.loads(shared.read_text()) == (
        candidate if source == "shared" else mock_token_data
    )
    assert [path for path, _ in requests].count("/token") == 1
    assert json.loads(requests[-1][1].content)["patientId"] == "selected"
    uploader.send_recent_data.assert_awaited_once()
    for secret in (*mock_token_data.values(), "revoked", "new-187", "server-187"):
        assert secret not in str(serialize(menu)) + str(serialize(result)) + caplog.text
    await flow.hass.data["carelink"]["sample"][const.COORDINATOR].async_shutdown()


@pytest.mark.parametrize(
    ("fault", "reason"),
    [
        ("account", "wrong_account"),
        ("country", "wrong_account"),
        ("rotation", "cannot_connect"),
        ("revoked", "invalid_auth"),
        ("outage", "cannot_connect"),
        ("link", "link_unavailable"),
        ("role", "link_unavailable"),
    ],
)
async def test_reauth_refuses_unrelated_or_unverified_upload(
    fault, reason, reauth, service, mock_token_data, tmp_path, caplog
):
    from homeassistant.components.file_upload import FileUploadData

    from tests.test_config_flow import UPLOAD, serialize

    caplog.set_level(logging.DEBUG)
    flow, entry, private = reauth
    _, responses, requests = service
    original = entry.data.copy(), private.read_bytes()
    marker = "wrong-187@example.invalid"
    token = token_with_payload(
        exp=9999999999,
        token_details={
            "country": "DE" if fault == "country" else "NL",
            "preferred_username": "testuser" if fault == "country" else marker,
        },
    )
    candidate = {**mock_token_data, "refresh_token": "new-187"}
    if fault in ("account", "country"):
        candidate["access_token"] = token
    elif fault == "rotation":
        responses["/token"] = {**mock_token_data, "access_token": token}
    elif fault == "link":
        responses["/links/patients"] = active(marker)
    elif fault == "role":
        responses["/users/me"] = {"role": "PATIENT"}
    elif fault == "revoked":
        responses["/token"] = httpx.Response(
            403, json={"error": "invalid_grant", "error_description": marker}
        )
    else:
        responses["/token"] = httpx.ReadTimeout(marker)
    files = FileUploadData(tmp_path, {UPLOAD: "logindata.json"})
    flow.hass.data["file_upload"] = files
    path = files.file_path(UPLOAD)
    path.parent.mkdir()
    path.write_text(json.dumps(candidate))
    await flow.async_step_reauth(entry.data)
    result = await flow.async_step_upload({"file": UPLOAD})
    assert result["errors"] == {"base": reason}
    assert not path.parent.exists()
    assert (entry.data, private.read_bytes()) == original
    flow.hass.config_entries.async_update_entry.assert_not_called()
    if fault in ("account", "country"):
        assert not requests
    elif fault in ("rotation", "revoked", "outage"):
        assert requests[-1][0] == "/token"
    assert "/display/message" not in [path for path, _ in requests]
    for secret in (marker, "new-187", "server-187", *mock_token_data.values()):
        assert secret not in str(serialize(result)) + caplog.text


async def test_reauth_legacy_requires_confirmation_and_rechecks_link(reauth, service):
    flow, entry, private = reauth
    del entry.data["patient_key"]
    original = entry.data.copy(), private.read_bytes()
    _, responses, requests = service
    await flow.async_step_reauth(entry.data)
    form = await flow.async_step_shared({})
    assert form["step_id"] == "person"
    assert (entry.data, private.read_bytes()) == original
    choice = form["data_schema"].schema["patient_key"].config["options"][0]["value"]
    responses["/links/patients"] = active("unrelated")
    assert (await flow.async_step_person({"patient_key": choice}))["errors"] == {
        "base": "link_unavailable"
    }
    assert (entry.data, private.read_bytes()) == original
    responses["/links/patients"] = active("unrelated", "selected")
    result = await flow.async_step_person({"patient_key": choice})
    assert result["reason"] == "reauth_successful"
    assert entry.data["patient_key"] == choice
    assert [path for path, _ in requests].count("/token") == 1


@pytest.mark.parametrize("legacy", [True, False])
async def test_cancel_during_reauth_validation(reauth, service, monkeypatch, legacy):
    flow, entry, private = reauth
    if legacy:
        del entry.data["patient_key"]
    original = entry.data.copy(), private.read_bytes()
    await flow.async_step_reauth(entry.data)
    post = api.CarelinkClient.post_async

    async def cancel(self, *args, **kwargs):
        flow.async_remove()
        return await post(self, *args, **kwargs)

    monkeypatch.setattr(api.CarelinkClient, "post_async", cancel)
    await flow.async_step_shared({})
    assert (entry.data, private.read_bytes()) == original
    assert not flow._pending and not flow._choices
    flow.hass.config_entries.async_update_entry.assert_not_called()


async def test_two_entries_get_distinct_repairs(
    link_flow, service, mock_token_data, tmp_path, monkeypatch
):
    """Use HA's actual flow manager and issue registry, with synthetic CareLink HTTP."""
    import inspect
    from pathlib import Path

    from homeassistant import config_entries, loader
    from homeassistant.helpers import issue_registry as ir

    hass = link_flow.hass
    (tmp_path / "custom_components").symlink_to(
        Path(api.__file__).resolve().parents[1], target_is_directory=True
    )
    loader.async_setup(hass)
    entries = hass.config_entries = config_entries.ConfigEntries(hass, {})
    await entries.async_initialize()
    # The shared-file source needs no upload server in this isolated test.
    monkeypatch.setattr(config_entries, "async_process_deps_reqs", AsyncMock())
    monkeypatch.setattr(entries, "async_setup", AsyncMock())
    reload = MagicMock()
    monkeypatch.setattr(entries, "async_schedule_reload", reload)
    extra = (
        {"subentries_data": ()}
        if "subentries_data" in inspect.signature(config_entries.ConfigEntry).parameters
        else {}
    )
    ids = []
    for name in ("first", "second"):
        entry = config_entries.ConfigEntry(
            data={"patientId": "selected", "scan_interval": 60},
            discovery_keys={},
            domain="carelink",
            minor_version=1,
            options={},
            source="user",
            title=name,
            unique_id=None,
            version=1,
            **extra,
        )
        await entries.async_add(entry)
        ids.append(entry.entry_id)
        api.save_login_data(
            tmp_path / f"carelink_logindata_{entry.entry_id}.json", mock_token_data
        )
        entry.async_start_reauth(hass)
        entry.async_start_reauth(hass)
    await hass.async_block_till_done()

    def repair(entry_id):
        return ir.async_get(hass).async_get_issue(
            "homeassistant", f"config_entry_reauth_carelink_{entry_id}"
        )

    assert len(entries.flow.async_progress_by_handler("carelink")) == 2
    first, second = ids
    for entry_id in ids:
        issue = repair(entry_id)
        assert list(issue.data) == ["flow_id"]
        assert issue.translation_placeholders == {
            "name": entries.async_get_entry(entry_id).title
        }
        assert all(value not in str(issue) for value in mock_token_data.values())
    original_second = repair(second).data["flow_id"]
    flow_id = repair(first).data["flow_id"]
    assert flow_id != original_second
    await entries.flow.async_configure(flow_id, {"next_step_id": "shared"})
    result = await entries.flow.async_configure(flow_id, {})
    assert result["reason"] == "reauth_successful"
    assert repair(first) is None and repair(second).data["flow_id"] == original_second
    assert {e.entry_id for e in entries.async_entries("carelink")} == set(ids)
    assert "login_data" not in entries.async_get_entry(second).data
    reload.assert_called_once_with(first)
    entries.flow.async_abort(original_second)
    await hass.async_stop(force=True)


@asynccontextmanager
async def status_sensors(hass, entry_id, client, uploader):
    """Run one entry with the real coordinator, sensors and HA state machine."""
    entry = MagicMock(
        entry_id=entry_id, data={}, state=ConfigEntryState.SETUP_IN_PROGRESS
    )
    data = {const.CLIENT: client, const.UPLOADER: {"1": uploader}}
    hass.data.setdefault(const.DOMAIN, {})[entry_id] = data
    coord = CarelinkCoordinator(hass, entry, timedelta(seconds=60))
    data[const.COORDINATOR] = coord
    attached = []
    try:
        assert coord.refresh_status == "not_run"
        assert coord.nightscout_status == ("not_run" if uploader else "disabled")
        await coord.async_config_entry_first_refresh()
        platform = EntityPlatform(
            hass=hass,
            logger=logging.getLogger(__name__),
            domain="sensor",
            platform_name=const.DOMAIN,
            platform=sensor,
            scan_interval=coord.update_interval,
            entity_namespace=None,
        )
        platform.config_entry = entry
        entities = []
        await sensor.async_setup_entry(hass, entry, entities.extend)
        for entity in entities:
            if (
                entity.translation_key not in ("refresh_status", "nightscout_status")
                and entity.entity_description.key != "last_sg_mgdl"
            ):
                continue
            if entity.translation_key:
                assert (
                    entity.unique_id == f"carelink_{entry_id}_{entity.translation_key}"
                )
                entity.entity_id = f"sensor.{entity.unique_id}"
            else:
                entity.entity_id = f"sensor.{entry_id}_{entity.unique_id}"
            entity.add_to_platform_start(hass, platform, None)
            await entity.add_to_platform_finish()
            attached.append(entity)

        def state(key):
            entity = next(e for e in attached if e.entity_description.key == key)
            return hass.states.get(entity.entity_id)

        yield coord, state
    finally:
        for entity in attached:
            await entity.async_remove()
            assert hass.states.get(entity.entity_id) is None
        await coord.async_shutdown()


async def test_status_recovery_and_entry_isolation(
    service, mock_nightscout_uploader, tmp_path, monkeypatch
):
    """A Nightscout outage must not invalidate CareLink or other entries."""
    client, responses, carelink_requests = service
    raw = responses["/display/message"]["patientData"]
    raw.update(
        clientTimeZoneName="UTC",
        conduitBatteryStatus="NORMAL",
        systemStatusMessage="NORMAL",
        pumpSuspended=False,
        activeInsulin=None,
        firstName="private-first",
        lastName="private-last",
    )
    now = datetime(2024, 1, 15, 12, 1, tzinfo=UTC)
    monkeypatch.setattr(dt_util, "utcnow", lambda: now)
    hass = HomeAssistant(str(tmp_path))
    hass.config_entries = ConfigEntries(hass, {})
    await hass.config_entries.async_initialize()
    if hasattr(device_registry, "async_setup"):
        device_registry.async_setup(hass)
        await device_registry.async_load(hass)
    await entity_registry.async_load(hass)
    other = create_client({"patientId": "selected"}, str(tmp_path), "other")
    other._async_client = client._async_client
    requests = []
    online = False
    reject_latest = True

    def respond(request):
        requests.append(request)
        if not online:
            raise httpx.ReadTimeout("private-network-error")
        if reject_latest and json.loads(request.content).get("sgv") == 120:
            return httpx.Response(503, text="private-response-error")
        return httpx.Response(200, json={"private-response": "private-value"})

    uploader = mock_nightscout_uploader
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        uploader._async_client = http
        async with (
            status_sensors(hass, "test_entry", client, uploader) as (coord, state),
            status_sensors(hass, "other", other, None) as (_, other_state),
        ):
            assert state("refresh_status").state == "success"
            assert state("nightscout_status").state == "failure"
            assert other_state("nightscout_status").state == "disabled"
            assert state("last_sg_mgdl").state == "120"
            assert [r.url.path for r in requests] == [
                "/api/v1/devicestatus",
                "/api/v1/entries",
            ]
            for key in ("refresh_status", "nightscout_status"):
                attrs = state(key).attributes
                assert not set(attrs) - {"friendly_name", "device_class", "options"}
                for private in (
                    "private-",
                    "MOCK123456",
                    "nightscout.example.com",
                    "mock_api_secret",
                    "120",
                ):
                    assert private not in json.dumps(dict(attrs))

            online = True
            await coord.async_refresh()
            assert state("nightscout_status").state == "partial_failure"
            assert len(requests) == 5
            reject_latest = False
            await coord.async_refresh()
            assert state("nightscout_status").state == "success"
            assert len(requests) == 7
            assert json.loads(requests[-1].content)["sgv"] == 120
            await coord.async_refresh()
            assert state("nightscout_status").state == "no_new_records"
            assert len(requests) == 8
            assert requests[-1].url.path == "/api/v1/devicestatus"
            assert all(r.method == "POST" for r in requests)

            good = responses["/display/message"]
            responses["/display/message"] = 503
            await coord.async_refresh()
            assert state("refresh_status").state == "failure"
            assert state("nightscout_status").state == "no_new_records"
            assert state("last_sg_mgdl").state == "unavailable"
            assert other_state("refresh_status").state == "success"
            assert other_state("nightscout_status").state == "disabled"
            assert len(requests) == 8
            # A second failed poll does not notify HA coordinator listeners.
            # Do not attempt an upload for a report that cannot be parsed.
            online = False
            responses["/display/message"] = {
                "patientData": {**raw, "averageSG": "invalid"}
            }
            await coord.async_refresh()
            assert state("refresh_status").state == coord.refresh_status == "failure"
            assert state("nightscout_status").state == coord.nightscout_status
            assert coord.nightscout_status == "no_new_records"
            assert state("last_sg_mgdl").state == "unavailable"
            assert len(requests) == 8
            online = True
            responses["/display/message"] = good
            raw["sgs"][0]["sg"] = 125
            await coord.async_refresh()
            assert state("refresh_status").state == "success"
            assert state("nightscout_status").state == "success"
            assert state("last_sg_mgdl").state == "125"
            assert len(requests) == 10
            assert sum(path == "/display/message" for path, _ in carelink_requests) == 8


async def test_unexpected_upload_error_is_private(coordinator, caplog):
    """Failures outside an individual POST cannot invalidate the CareLink poll."""
    coordinator.uploader.send_recent_data.side_effect = RuntimeError(
        "private-upload-error"
    )
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert coordinator.refresh_status == "success"
    assert coordinator.nightscout_status == "failure"
    assert coordinator.data["last_sg_mgdl"] == 120
    assert "Nightscout upload failed" in caplog.text
    assert "private-upload-error" not in caplog.text


@pytest.mark.parametrize(
    ("header", "seconds"),
    [
        ("120", 120),
        ("000120", 120),
        ("0" * 5000 + "120", 120),
        ("Tuesday, 01-Jan-30 00:02:00 GMT", 120),
        ("Tue Jan  1 00:02:00 2030", 120),
        ("Tuesday, 01-Jan-30 00:02:00", None),
        ("Tue Jan 01 00:02:00 2030", None),
        ("Wed Jan  1 00:02:00 2030", None),
        ("Monday, 01-Jan-30 00:02:00 GMT", None),
        ("Tue, 01 Jan 2030 00:02:00 +0000", None),
        (" 030 ", 30),
        ("86400", 86400),
        ("Tue, 01 Jan 2030 00:02:00 GMT", 120),
        ("Mon, 31 Dec 2029 23:59:59 GMT", None),
        ("Tue, 01 Jan 2030 00:02:00", None),
        ("Tue, 01 Jan 2030 00:02:00 GMT invalid", None),
        ("0", None),
        ("-30", None),
        ("1.5", None),
        ("86401", None),
        ("1" * 5000, None),
        ("60, 90", None),
        ("", None),
        (None, None),
    ],
)
def test_retry_delay(header, seconds):
    now = datetime(2030, 1, 1, tzinfo=UTC)
    assert api.retry_delay(header, now) == seconds


@pytest.mark.parametrize(
    "endpoint",
    ["discovery", "/sso", "/users/me", "/links/patients", "/display/message", "/token"],
)
async def test_retry_after_first_setup(coordinator, service, endpoint, caplog):
    """First-refresh delay support arrived later than normal retry support."""
    caplog.set_level(logging.DEBUG)
    _, responses, requests = service
    if endpoint == "/token":
        responses["/users/me"] = 401
    responses[endpoint] = httpx.Response(
        503, headers={"Retry-After": "120"}, text="private-retry-body"
    )
    with pytest.raises(ConfigEntryNotReady) as failure:
        await coordinator.async_config_entry_first_refresh()
    cause = failure.value.__cause__
    assert isinstance(cause, UpdateFailed)
    if "retry_after" in inspect.signature(UpdateFailed).parameters:
        assert cause.retry_after == 120
    if "retry_after" in inspect.signature(ConfigEntryNotReady).parameters:
        assert failure.value.retry_after == 120
    assert [path for path, _ in requests].count(endpoint) == 1
    assert "private-retry-body" not in caplog.text
    coordinator.uploader.send_recent_data.assert_not_awaited()


@pytest.mark.parametrize(
    ("status", "hint", "expected"),
    [(429, "120", 120), (503, "120", 120), (500, "120", 60), (503, "invalid", 60)],
)
async def test_retry_schedule(coordinator, service, status, hint, expected):
    """The HA timer uses one delay, then resumes the normal poll interval."""
    _, responses, requests = service
    endpoint = "/display/message"
    good = responses[endpoint]
    await coordinator.async_refresh()
    coordinator.config_entry.pref_disable_polling = False
    unsubscribe = coordinator.async_add_listener(lambda: None)
    try:
        responses[endpoint] = httpx.Response(status, headers={"Retry-After": hint})
        await coordinator.async_refresh()
        assert type(coordinator.last_exception) is UpdateFailed
        if "retry_after" not in inspect.signature(UpdateFailed).parameters:
            expected = 60
        timer = coordinator._unsub_refresh.__self__
        assert timer.when() - coordinator.hass.loop.time() == pytest.approx(
            expected, abs=1.1
        )
        responses[endpoint] = good
        await coordinator.async_refresh()
        assert coordinator.last_update_success
        assert timer.cancelled()
        timer = coordinator._unsub_refresh.__self__
        assert timer.when() - coordinator.hass.loop.time() == pytest.approx(60, abs=1.1)
        assert [path for path, _ in requests].count(endpoint) == 3
        assert all(path != "/token" for path, _ in requests)
    finally:
        unsubscribe()


async def test_retry_unreachable(coordinator, service, caplog):
    caplog.set_level(logging.DEBUG)
    _, responses, _ = service
    responses["/display/message"] = httpx.ConnectError("private-server")
    await coordinator.async_refresh()
    assert type(coordinator.last_exception) is getattr(
        update_coordinator, "UpdateFailedUnreachable", UpdateFailed
    )
    assert "private-server" not in caplog.text
