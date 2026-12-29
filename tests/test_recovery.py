"""Exercise login and polling with real HA coordination and simulated HTTP."""

import base64
import json
import logging
import os
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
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
    client = create_client({}, str(tmp_path), "sample")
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
        entry.entry_id: {const.CLIENT: client, const.UPLOADER: AsyncMock()}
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


async def test_new_login_revalidates_automatic_patient(coordinator, service, tmp_path):
    _, responses, requests = service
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
    assert requests[-1][0] == "/users/me"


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
    assert [path for path, _ in requests] == ["/token", "/display/message"]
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
        assert requests == []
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
