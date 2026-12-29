"""Follow several CareLink links in a real Home Assistant profile."""

import asyncio
import hashlib
import inspect
import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
import voluptuous as vol
from homeassistant.components.recorder import get_instance, history
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import callback
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import UpdateFailed

from custom_components.carelink import NightscoutUploader, api

from . import test_recovery
from .blueprints import running_blueprint
from .test_alerts_blueprint import SOURCES as ALERTS
from .test_entity_registry import SOURCES, account, owned
from .test_recovery import active

service = test_recovery.service

FIRST = "first-person@example.invalid"
SECOND = "second-person@example.invalid"
THIRD = "third-person@example.invalid"
DESTINATIONS = {
    FIRST: {
        "nightscout_url": "https://ns.invalid/Family",
        "nightscout_api": "private-first",
    },
    SECOND: {
        "nightscout_url": "https://ns.invalid/family",
        "nightscout_api": "private-second",
    },
}


def us_login(mock_token_data):
    return {
        **mock_token_data,
        "access_token": test_recovery.token_with_payload(
            exp=9999999999,
            token_details={"country": "US", "preferred_username": "partner"},
        ),
    }


def use_us_region(responses):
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


@pytest.fixture
async def household(monkeypatch, service, mock_recent_data):
    client, responses, requests = service
    when = (datetime.now(UTC) - timedelta(minutes=3)).isoformat()
    readings = {}
    sent = []
    failures = {}
    for person, value in ((FIRST, 111), (SECOND, 222), (THIRD, 333)):
        # Same name, same phone serial and model, same timestamps.
        readings[person] = {
            **mock_recent_data,
            "patientUsername": person,
            "clientTimeZoneName": "UTC",
            "lastConduitDateTime": when,
            "conduitBatteryStatus": "OK",
            "systemStatusMessage": "OK",
            "pumpSuspended": False,
            "reservoirRemainingUnits": value,
            "activeInsulin": {"amount": value / 100, "datetime": when},
            "sgs": [
                {"sg": value, "timestamp": when, "sensorState": "NO_ERROR_MESSAGE"}
            ],
            "markers": [
                {
                    "type": "AUTO_BASAL_DELIVERY",
                    "timestamp": when,
                    "data": {"dataValues": {"bolusAmount": value / 100}},
                }
            ],
        }

    def display(request):
        person = json.loads(request.content)["patientId"]
        return {"patientId": person, "patientData": readings[person]}

    responses["/links/patients"] = active(FIRST, SECOND)
    responses["/display/message"] = display

    async def api_client(self):
        return client._async_client

    def track(request):
        body = json.loads(request.content) if request.content else None
        sent.append((request.url.path, request.headers["api-secret"], body))
        outcome = failures.get(request.url.path, 200)
        if isinstance(outcome, str):
            return httpx.Response(307, headers={"Location": outcome})
        return httpx.Response(outcome, json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(track)) as http:

        async def uploader_client(self):
            return http

        monkeypatch.setattr(api.CarelinkClient, "async_client", api_client)
        monkeypatch.setattr(NightscoutUploader, "async_client", uploader_client)
        yield readings, responses, requests, sent, failures


async def manage(hass, entry, step):
    flow = hass.config_entries.flow
    menu = await flow.async_init(
        "carelink", context={"source": "reconfigure", "entry_id": entry.entry_id}
    )
    assert menu["type"] == "menu" and step in menu["menu_options"]
    return await flow.async_configure(menu["flow_id"], {"next_step_id": step})


async def submit(hass, screen, data):
    return await hass.config_entries.flow.async_configure(screen["flow_id"], data)


async def finish(hass, screen, data):
    result = await submit(hass, screen, data)
    assert result["reason"] == "reconfigure_successful"
    await hass.async_block_till_done()


def rows(hass, entry):
    return {row.unique_id: row for row in owned(hass, entry)}


def sample(hass, entry, slot, key="last_sg_mgdl"):
    scope = entry.entry_id if slot == "1" else f"{entry.entry_id}_{slot}"
    return rows(hass, entry)[f"carelink_{scope}_{key}"]


async def install(hass):
    entry = account(FIRST, nightscout_path_confirmed=True, **DESTINATIONS[FIRST])
    await hass.config_entries.async_add(entry)
    await hass.async_block_till_done()
    assert entry.state == ConfigEntryState.LOADED
    return entry


async def add_second(hass, entry, *, upload=False):
    screen = await manage(hass, entry, "add_person")
    schema = screen["data_schema"]
    with pytest.raises(vol.Invalid):
        schema({"patient_key": api.patient_key(FIRST)})
    assert (
        schema({"patient_key": api.patient_key(SECOND)})["enable_nightscout"] is False
    )
    values = {"patient_key": api.patient_key(SECOND), "enable_nightscout": upload}
    if upload:
        screen = await submit(hass, screen, values)
        assert screen["step_id"] == "nightscout"
        screen = await submit(hass, screen, {})
        assert screen["errors"] == {"base": "invalid_nightscout"}
        values = DESTINATIONS[SECOND]
    await finish(hass, screen, values)


def assert_destinations(sent, expected):
    counts = {FIRST: [], SECOND: []}
    for path, digest, body in sent:
        person = {"/Family": FIRST, "/family": SECOND}[path.split("/api/")[0]]
        value = {FIRST: 111, SECOND: 222}[person]
        assert (
            digest
            == hashlib.sha512(
                DESTINATIONS[person]["nightscout_api"].encode()
            ).hexdigest()
        )
        if body is None:
            assert path.endswith("/devicestatus.json")
            continue
        endpoint = path.split("/")[-1]
        counts[person].append(endpoint)
        assert FIRST not in str(body) and SECOND not in str(body)
        if endpoint == "devicestatus":
            assert body["pump"]["reservoir"] == value
            assert body["pump"]["iob"] == {"bolusiob": value / 100}
        elif endpoint == "entries":
            assert body["sgv"] == value
        else:
            assert endpoint == "treatments" and body["absolute"] == round(
                value / 100 * 12, 3
            )
    assert counts == expected


async def test_same_account_glucose_groups(tmp_path, household):
    """Preserve SugarTV suffixes even if two links share a device name."""
    readings, *_ = household
    # Match the generated label of the second device with the first one.
    readings[FIRST].update(firstName="CareLink", lastName="2", lastSGTrend="UP")
    readings[SECOND]["lastSGTrend"] = "DOWN"
    async with running_blueprint(tmp_path, "readings", SOURCES) as hass:
        entry = await install(hass)
        await add_second(hass, entry)
        for slot, direction in (("1", "UP"), ("2", "DOWN")):
            trend = sample(hass, entry, slot, "last_sg_trend")
            timestamp = sample(hass, entry, slot, "last_sg_timestamp")
            assert hass.states.is_state(trend.entity_id, direction)
            for key, suffix in (
                ("last_sg_mgdl", "last_glucose_level_mg_dl"),
                ("last_sg_mmol", "last_glucose_level_mmol"),
            ):
                glucose = sample(hass, entry, slot, key)
                assert glucose.entity_id.endswith(suffix)
                prefix = glucose.entity_id.removesuffix(suffix)
                assert prefix + "last_glucose_trend" == trend.entity_id
                assert prefix + "last_glucose_update" == timestamp.entity_id


@pytest.mark.parametrize("reload_on_conflict", [False, True])
async def test_pump_replacement_keeps_each_persons_device(
    tmp_path, household, reload_on_conflict
):
    """A new model updates one device in place, including after a reload."""
    readings, _, _, sent, _ = household
    for person, model in ((FIRST, "MMT-1884"), (SECOND, "MMT-1885")):
        readings[person].update(
            medicalDeviceFamily="NGP",
            medicalDeviceInformation={"modelNumber": model},
            pumpModelNumber=model,
            cgmInfo={"sensorType": "DURABLE"},
        )
    async with running_blueprint(tmp_path, "readings", SOURCES, record=True) as hass:
        entry = account(FIRST)
        await hass.config_entries.async_add(entry)
        await hass.async_block_till_done()
        await add_second(hass, entry)
        devices = dr.async_get(hass)
        first = sample(hass, entry, "1")
        second = sample(hass, entry, "2")
        assert first.device_id != second.device_id
        disabled = sample(hass, entry, "2", "active_insulin")
        er.async_get(hass).async_update_entity(
            disabled.entity_id, disabled_by=er.RegistryEntryDisabler.USER
        )

        def identity():
            return {
                r.entity_id: (r.id, r.unique_id, r.device_id, r.disabled_by)
                for r in owned(hass, entry)
            }

        def check(model, battery):
            assert devices.async_get(first.device_id).model == "MMT-1884"
            assert devices.async_get(second.device_id).model == model
            number = sample(hass, entry, "2", "medical_device_model_number")
            phone = sample(hass, entry, "2", "conduit_battery_status")
            assert hass.states.is_state(number.entity_id, model or "unknown")
            assert hass.states.is_state(phone.entity_id, battery)
            assert identity() == original

        original = identity()
        assert len(original) == 96
        check("MMT-1885", "100")
        recorder = get_instance(hass)
        await recorder.async_block_till_done()
        readings[SECOND]["medicalDeviceInformation"]["modelNumber"] = "MMT-1886"
        readings[SECOND]["sgs"][0]["sg"] = 224
        if reload_on_conflict:
            assert await hass.config_entries.async_reload(entry.entry_id)
            await hass.async_block_till_done()
        else:
            await hass.data["carelink"][entry.entry_id]["people"]["2"].async_refresh()
        check(None, "unknown")
        del readings[SECOND]["pumpModelNumber"]
        await hass.data["carelink"][entry.entry_id]["people"]["2"].async_refresh()
        check("MMT-1886", "100")
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        check("MMT-1886", "100")
        assert hass.states.get(disabled.entity_id) is None
        await recorder.async_block_till_done()
        states = await recorder.async_add_executor_job(
            history.get_last_state_changes, hass, 20, second.entity_id
        )
        values = {s.state for s in states[second.entity_id]}
        assert {"222", "224"} <= values and "111" not in values
        assert not sent


async def test_two_destinations_and_restart(tmp_path, household, caplog):
    readings, responses, requests, sent, failures = household
    async with running_blueprint(tmp_path, "readings", SOURCES, record=True) as hass:
        entry = await install(hass)
        before = {r.entity_id: r.id for r in owned(hass, entry)}
        assert len(before) == 48
        assert_destinations(
            sent, {FIRST: ["devicestatus", "entries", "treatments"], SECOND: []}
        )
        sent.clear()
        responses["/links/patients"] = active(SECOND, FIRST)
        failures["/family/api/v1/entries"] = 503
        await add_second(hass, entry, upload=True)
        assert len(owned(hass, entry)) == 96
        assert before.items() <= {r.entity_id: r.id for r in owned(hass, entry)}.items()
        assert_destinations(
            sent,
            {
                FIRST: ["devicestatus"],
                SECOND: ["devicestatus", "entries", "treatments"],
            },
        )
        statuses = [
            hass.states.get(sample(hass, entry, number, key).entity_id).state
            for number in ("1", "2")
            for key in ("refresh_status", "nightscout_status")
        ]
        assert statuses == ["success", "no_new_records", "success", "partial_failure"]
        for data in (json.dumps(statuses), caplog.text):
            assert not any(
                word in data
                for word in (
                    FIRST,
                    SECOND,
                    entry.entry_id,
                    "private-first",
                    "private-second",
                    "ns.invalid",
                    api.patient_key(FIRST),
                )
            )
        first = sample(hass, entry, "1")
        second = sample(hass, entry, "2")
        assert first.device_id != second.device_id
        for row in (first, second):
            assert (
                len([r for r in owned(hass, entry) if r.device_id == row.device_id])
                == 48
            )
        assert hass.states.is_state(first.entity_id, "111")
        assert hass.states.is_state(second.entity_id, "222")
        await get_instance(hass).async_block_till_done()
        initial = {r.entity_id: (r.id, r.device_id) for r in owned(hass, entry)}
    assert FIRST not in (tmp_path / ".storage" / "core.config_entries").read_text()
    assert SECOND not in (tmp_path / ".storage" / "core.config_entries").read_text()
    failures.clear()
    sent.clear()
    requests.clear()
    responses["/links/patients"] = active(FIRST, SECOND)
    async with running_blueprint(tmp_path, "readings", SOURCES, record=True) as hass:
        entry = hass.config_entries.async_get_entry(entry.entry_id)
        assert entry.state == ConfigEntryState.LOADED
        assert [p for p, _ in requests].count("/users/me") == 1
        assert_destinations(
            sent, {FIRST: ["devicestatus"], SECOND: ["devicestatus", "entries"]}
        )
        assert initial == {r.entity_id: (r.id, r.device_id) for r in owned(hass, entry)}
        recorder = get_instance(hass)
        await recorder.async_block_till_done()
        for row, value, other in ((first, "111", "222"), (second, "222", "111")):
            states = await recorder.async_add_executor_job(
                history.get_last_state_changes, hass, 20, row.entity_id
            )
            seen = {s.state for s in states[row.entity_id]}
            assert value in seen and other not in seen
        coordinators = hass.data["carelink"][entry.entry_id]["people"]
        assert coordinators["1"].client is coordinators["2"].client
        sent.clear()
        requests.clear()
        responses["/token"] = {
            **responses["/token"],
            "refresh_token": "rotated-private",
        }
        display = responses["/display/message"]

        def renew_once(request):
            responses["/display/message"] = display
            return 401

        responses["/display/message"] = renew_once
        await asyncio.gather(*(c.async_refresh() for c in coordinators.values()))
        assert [p for p, _ in requests].count("/token") == 1
        assert (
            json.loads(
                (tmp_path / f"carelink_logindata_{entry.entry_id}.json").read_text()
            )["refresh_token"]
            == "rotated-private"
        )
        assert_destinations(sent, {FIRST: [], SECOND: ["devicestatus"]})
        sent.clear()
        await asyncio.gather(*(c.async_refresh() for c in coordinators.values()))
        assert_destinations(sent, {FIRST: ["devicestatus"], SECOND: ["devicestatus"]})
        sent.clear()
        readings[SECOND]["patientUsername"] = FIRST
        await coordinators["2"].async_refresh()
        assert not sent and hass.states.is_state(second.entity_id, "unavailable")
        assert hass.states.is_state(first.entity_id, "111")
        await hass.config_entries.async_remove(entry.entry_id)
        assert not list(tmp_path.glob("carelink_ns_dedup_*"))
        assert not (tmp_path / f"carelink_logindata_{entry.entry_id}.json").exists()
        assert (tmp_path / "carelink_logindata.json").exists()


@pytest.mark.parametrize("slot", ["1", "2"])
async def test_missing_and_removed_person(tmp_path, household, slot):
    _, responses, requests, sent, _ = household
    async with running_blueprint(tmp_path, "readings", SOURCES) as hass:
        entry = await install(hass)
        await add_second(hass, entry, upload=True)
        survivor = "2" if slot == "1" else "1"
        gone = sample(hass, entry, slot)
        keep = sample(hass, entry, survivor)
        person = FIRST if slot == "1" else SECOND
        other = SECOND if slot == "1" else FIRST
        responses["/links/patients"] = active(THIRD, other)
        sent.clear()
        requests.clear()
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state == ConfigEntryState.LOADED
        assert hass.states.is_state(gone.entity_id, "unavailable")
        assert hass.states.is_state(keep.entity_id, "222" if slot == "1" else "111")
        assert_destinations(sent, {person: [], other: ["devicestatus"]})
        scope = entry.entry_id if slot == "1" else f"{entry.entry_id}_2"
        issue_id = f"link_{hashlib.sha256(scope.encode()).hexdigest()}"
        assert ir.async_get(hass).async_get_issue("carelink", issue_id)
        sent.clear()
        screen = await manage(hass, entry, "remove_person")
        await finish(hass, screen, {"person": slot})
        assert not ir.async_get(hass).async_get_issue("carelink", issue_id)
        assert not (tmp_path / f"carelink_ns_dedup_{scope}.json").exists()
        assert not er.async_get(hass).async_get(gone.entity_id)
        assert not dr.async_get(hass).async_get(gone.device_id)
        assert api.patient_key(person) not in str(entry.data)
        assert DESTINATIONS[person]["nightscout_api"] not in str(entry.data)
        assert len(owned(hass, entry)) == 48
        assert sample(hass, entry, survivor).id == keep.id
        assert_destinations(sent, {person: [], other: ["devicestatus"]})
        assert [
            json.loads(r.content)["patientId"]
            for p, r in requests
            if p == "/display/message"
        ] == [other, other]
        screen = await manage(hass, entry, "add_person")
        sent.clear()
        await finish(hass, screen, {"patient_key": api.patient_key(THIRD)})
        assert_destinations(sent, {person: [], other: ["devicestatus"]})
        assert sample(hass, entry, survivor).id == keep.id
        assert sample(hass, entry, "3").entity_id not in {
            gone.entity_id,
            keep.entity_id,
        }
        assert not hass.states.get(gone.entity_id)
        assert hass.states.is_state(sample(hass, entry, "3").entity_id, "333")


async def test_one_account_repair_with_a_missing_first_link(tmp_path, household):
    _, responses, requests, sent, _ = household
    async with running_blueprint(tmp_path, "readings", SOURCES) as hass:
        entry = await install(hass)
        await add_second(hass, entry, upload=True)
        people = entry.data["people"]
        before = {r.entity_id: (r.id, r.device_id) for r in owned(hass, entry)}
        runtime = hass.data["carelink"][entry.entry_id]
        grants = responses["/token"]
        display = responses["/display/message"]
        responses["/display/message"] = 401
        responses["/token"] = httpx.Response(400, json={"error": "invalid_grant"})
        requests.clear()
        sent.clear()
        await asyncio.gather(*(c.async_refresh() for c in runtime["people"].values()))
        await hass.async_block_till_done()
        assert [p for p, _ in requests].count("/token") == 1
        assert not sent
        (repair,) = hass.config_entries.flow.async_progress_by_handler("carelink")
        assert repair["context"]["source"] == "reauth"
        screen = await submit(hass, repair, {"next_step_id": "shared"})
        responses["/token"] = {**grants, "refresh_token": "renewed-account"}
        responses["/display/message"] = display
        responses["/links/patients"] = active(THIRD)
        private = tmp_path / f"carelink_logindata_{entry.entry_id}.json"
        saved = private.read_bytes()
        screen = await submit(hass, screen, {})
        assert screen["errors"] == {"base": "link_unavailable"}
        assert not sent and private.read_bytes() == saved
        responses["/links/patients"] = active(THIRD, SECOND)
        assert (await submit(hass, screen, {}))["reason"] == "reauth_successful"
        await hass.async_block_till_done()
        assert entry.data["people"] == people
        assert json.loads(private.read_bytes())["refresh_token"] == "renewed-account"
        assert before == {r.entity_id: (r.id, r.device_id) for r in owned(hass, entry)}
        assert hass.states.is_state(sample(hass, entry, "1").entity_id, "unavailable")
        assert hass.states.is_state(sample(hass, entry, "2").entity_id, "222")
        assert_destinations(sent, {FIRST: [], SECOND: ["devicestatus"]})
        responses["/links/patients"] = active(SECOND, FIRST)
        sent.clear()
        await hass.data["carelink"][entry.entry_id]["people"]["1"].async_refresh()
        assert_destinations(sent, {FIRST: ["devicestatus"], SECOND: []})
        assert hass.states.is_state(sample(hass, entry, "1").entity_id, "111")


async def test_opt_in_and_disabling_are_per_person(tmp_path, household):
    _, responses, _, sent, _ = household
    async with running_blueprint(tmp_path, "readings", SOURCES) as hass:
        entry = await install(hass)
        sent.clear()
        screen = await manage(hass, entry, "add_person")
        responses["/links/patients"] = active(FIRST, THIRD)
        assert (await submit(hass, screen, {"patient_key": api.patient_key(SECOND)}))[
            "reason"
        ] == "unrelated_links"
        assert "people" not in entry.data and not sent
        responses["/links/patients"] = active(FIRST, SECOND)
        await add_second(hass, entry)
        assert_destinations(sent, {FIRST: ["devicestatus"], SECOND: []})
        assert entry.data["people"]["2"] == {"patient_key": api.patient_key(SECOND)}
        sent.clear()
        screen = await manage(hass, entry, "configure_person")
        screen = await submit(hass, screen, {"person": "2"})
        assert screen["data_schema"]({})["enable_nightscout"] is False
        screen = await submit(hass, screen, {"enable_nightscout": True})
        screen = await submit(hass, screen, {})
        assert screen["errors"] == {"base": "invalid_nightscout"}
        await finish(hass, screen, DESTINATIONS[SECOND])
        assert_destinations(
            sent,
            {
                FIRST: ["devicestatus"],
                SECOND: ["devicestatus", "entries", "treatments"],
            },
        )
        sent.clear()
        screen = await manage(hass, entry, "configure_person")
        screen = await submit(hass, screen, {"person": "1"})
        assert screen["data_schema"]({})["enable_nightscout"] is True
        await finish(hass, screen, {"enable_nightscout": False})
        assert "nightscout_url" not in entry.data["people"]["1"]
        assert "nightscout_api" not in entry.data["people"]["1"]
        assert_destinations(sent, {FIRST: [], SECOND: ["devicestatus"]})


async def test_alerts_stay_with_the_original_device(tmp_path, household):
    readings, _, _, _, _ = household
    actions = {
        "on_suspended": [{"event": "test_suspended"}],
        "on_notification": [{"event": "test_notification"}],
    }
    async with running_blueprint(tmp_path, "alerts", ALERTS | actions) as hass:
        entry = await install(hass)
        for key, source in (
            ("binary_sensor_conduit_in_range", "connection"),
            ("pump_suspended", "suspension"),
            ("active_notification", "notification"),
        ):
            er.async_get(hass).async_update_entity(
                sample(hass, entry, "1", key).entity_id, new_entity_id=ALERTS[source]
            )
        await hass.async_block_till_done()
        await add_second(hass, entry)
        events = []

        @callback
        def observe(event):
            events.append(event.event_type)

        for event_type in ("test_suspended", "test_notification"):
            hass.bus.async_listen(event_type, observe)
        for person, number in ((SECOND, "2"), (FIRST, "1")):
            when = readings[person]["lastConduitDateTime"]
            readings[person].update(
                pumpSuspended=True,
                lastAlarm={"GUID": "same-notice", "dateTime": when, "faultId": 820},
                notificationHistory={
                    "clearedNotifications": [
                        {"dateTime": when, "referenceGUID": "other"}
                    ]
                },
            )
            await hass.data["carelink"][entry.entry_id]["people"][
                number
            ].async_refresh()
            await hass.async_block_till_done()
            if person == SECOND:
                assert events == []
        assert sorted(events) == ["test_notification", "test_suspended"]


@pytest.mark.parametrize("mixed", [False, True])
async def test_reading_triggers_require_matching_devices(tmp_path, household, mixed):
    readings, _, _, _, _ = household
    async with running_blueprint(tmp_path, "readings", SOURCES) as hass:
        entry = await install(hass)

        def rename(number, key, source):
            er.async_get(hass).async_update_entity(
                sample(hass, entry, number, key).entity_id,
                new_entity_id=SOURCES[source],
            )

        rename("1", "last_sg_timestamp", "timestamp")
        if not mixed:
            rename("1", "reading_delayed", "delay")
        await hass.async_block_till_done()
        await add_second(hass, entry)
        if mixed:
            rename("2", "reading_delayed", "delay")
        await hass.async_block_till_done()
        events = []

        @callback
        def observe(event):
            events.append(event.event_type)

        hass.bus.async_listen("test_reading", observe)
        for person, number in ((SECOND, "2"), (FIRST, "1")):
            readings[person]["sgs"][0]["timestamp"] = (
                datetime.now(UTC) - timedelta(minutes=1)
            ).isoformat()
            await hass.data["carelink"][entry.entry_id]["people"][
                number
            ].async_refresh()
            await asyncio.sleep(0)
            await hass.async_block_till_done()
            if person == SECOND:
                assert events == []
        assert events == ([] if mixed else ["test_reading"])


async def test_paused_destination_stays_with_its_person(tmp_path, household):
    """Adding a confirmed link must not authorize the original unconfirmed URL."""
    _, _, _, sent, _ = household
    async with running_blueprint(tmp_path, "readings", SOURCES) as hass:
        entry = account(FIRST, **DESTINATIONS[FIRST])
        await hass.config_entries.async_add(entry)
        await hass.async_block_till_done()
        assert not sent
        await add_second(hass, entry, upload=True)
        assert_destinations(
            sent, {FIRST: [], SECOND: ["devicestatus", "entries", "treatments"]}
        )
        assert "nightscout_path_confirmed" not in entry.data["people"]["2"]
        screen = await manage(hass, entry, "configure_person")
        screen = await submit(hass, screen, {"person": "1"})
        screen = await submit(hass, screen, {"enable_nightscout": True})
        screen = await submit(hass, screen, {})
        assert screen["errors"] == {"base": "confirm_nightscout"}
        sent.clear()
        await finish(hass, screen, DESTINATIONS[FIRST])
        assert entry.data["people"]["1"]["nightscout_path_confirmed"] is True
        assert "nightscout_path_confirmed" not in entry.data["people"]["2"]
        assert_destinations(
            sent,
            {
                FIRST: ["devicestatus", "entries", "treatments"],
                SECOND: ["devicestatus"],
            },
        )
        screen = await manage(hass, entry, "remove_person")
        await finish(hass, screen, {"person": "1"})
        assert "nightscout_path_confirmed" not in str(entry.data)


async def test_redirect_between_two_people_stops_at_the_chosen_path(
    tmp_path, household
):
    _, _, _, sent, failures = household
    async with running_blueprint(tmp_path, "readings", SOURCES) as hass:
        entry = await install(hass)
        sent.clear()
        screen = await manage(hass, entry, "add_person")
        screen = await submit(
            hass,
            screen,
            {"patient_key": api.patient_key(SECOND), "enable_nightscout": True},
        )
        failures["/family/api/v1/devicestatus.json"] = (
            "/Family/api/v1/devicestatus.json"
        )
        screen = await submit(hass, screen, DESTINATIONS[SECOND])
        assert [p for p, _, _ in sent] == ["/family/api/v1/devicestatus.json"]
        assert screen["errors"] == {"base": "nightscout_unreachable"}
        failures.clear()
        for endpoint in ("devicestatus", "entries", "treatments"):
            failures["/family/api/v1/" + endpoint] = "/Family/api/v1/" + endpoint
        sent.clear()
        await finish(hass, screen, DESTINATIONS[SECOND])
        assert_destinations(
            sent,
            {
                FIRST: ["devicestatus"],
                SECOND: ["devicestatus", "entries", "treatments"],
            },
        )
        assert hass.states.is_state(
            sample(hass, entry, "2", "nightscout_status").entity_id, "failure"
        )
        sent.clear()
        await hass.data["carelink"][entry.entry_id]["people"]["2"].async_refresh()
        assert_destinations(
            sent, {FIRST: [], SECOND: ["devicestatus", "entries", "treatments"]}
        )


@pytest.mark.parametrize("removed", ["1", "2"])
@pytest.mark.parametrize("action", ["upload", "validate"])
async def test_keep_direct_urls_after_removal(tmp_path, household, removed, action):
    """Use only the remaining person's direct URL, including after reload."""
    _, _, _, sent, failures = household
    person, path, other = (
        (FIRST, "/Family", "/family")
        if removed == "2"
        else (SECOND, "/family", "/Family")
    )
    endpoint = "/api/v1/devicestatus"
    async with running_blueprint(tmp_path, "readings", SOURCES) as hass:
        entry = await install(hass)
        await add_second(hass, entry, upload=True)
        sent.clear()
        if action == "upload":
            failures[path + endpoint] = other + endpoint
        screen = await manage(hass, entry, "remove_person")
        await finish(hass, screen, {"person": removed})
        if action == "upload":
            assert [url for url, _, _ in sent] == [path + endpoint]
            assert_destinations(
                sent,
                {
                    FIRST: ["devicestatus"] if person == FIRST else [],
                    SECOND: ["devicestatus"] if person == SECOND else [],
                },
            )
        else:
            sent.clear()
            endpoint += ".json"
            failures[path + endpoint] = other + endpoint
            screen = await manage(hass, entry, "configure_person")
            screen = await submit(hass, screen, {"enable_nightscout": True})
            screen = await submit(hass, screen, DESTINATIONS[person])
            assert [url for url, _, _ in sent] == [path + endpoint]
            assert screen["errors"] == {"base": "nightscout_unreachable"}


async def test_original_single_person_redirect(tmp_path, household):
    """An entry never used for multiple people retains same-origin redirects."""
    _, _, _, sent, failures = household
    async with running_blueprint(tmp_path, "readings", SOURCES) as hass:
        entry = await install(hass)
        failures["/Family/api/v1/devicestatus"] = "/Family/redirect"
        sent.clear()
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        assert [p for p, _, _ in sent] == [
            "/Family/api/v1/devicestatus",
            "/Family/redirect",
        ]


@pytest.mark.parametrize("operation", ["upload", "validate"])
@pytest.mark.parametrize("hop", [1, 2])
async def test_redirect_while_adding_a_person(
    tmp_path, household, monkeypatch, operation, hop
):
    """Recheck the selection after each delayed HTTP response."""
    async with running_blueprint(tmp_path, "readings", SOURCES) as hass:
        entry = await install(hass)
        gate, resume = asyncio.Event(), asyncio.Event()
        outgoing = []
        path = "/Family/api/v1/devicestatus"
        if operation == "validate":
            path += ".json"
        target = path.replace("/Family/", "/family/")
        intermediate = "/Family/next"

        async def hold(request):
            current = request.url.path
            outgoing.append((current, request.headers["api-secret"]))
            if current == path and hop == 2:
                return httpx.Response(307, headers={"Location": intermediate})
            if current in (path, intermediate) and not gate.is_set():
                gate.set()
                await resume.wait()
                return httpx.Response(307, headers={"Location": target})
            return httpx.Response(200, json={})

        async with httpx.AsyncClient(transport=httpx.MockTransport(hold)) as http:

            async def uploader_client(self):
                return http

            monkeypatch.setattr(NightscoutUploader, "async_client", uploader_client)
            if operation == "upload":
                ongoing = hass.data["carelink"][entry.entry_id]["people"][
                    "1"
                ].async_refresh()
            else:
                change = await manage(hass, entry, "configure_person")
                change = await submit(hass, change, {"enable_nightscout": True})
                ongoing = submit(hass, change, DESTINATIONS[FIRST])
            screen = await manage(hass, entry, "add_person")
            screen = await submit(
                hass,
                screen,
                {"patient_key": api.patient_key(SECOND), "enable_nightscout": True},
            )
            async with asyncio.timeout(10):
                pending = asyncio.create_task(ongoing)
                await gate.wait()
                selection = asyncio.create_task(
                    submit(hass, screen, DESTINATIONS[SECOND])
                )
                while "people" not in entry.data:
                    await asyncio.sleep(0)
                resume.set()
                _, result = await asyncio.gather(pending, selection)
                assert result["reason"] == "reconfigure_successful"
                await hass.async_block_till_done()

        first_secret = hashlib.sha512(
            DESTINATIONS[FIRST]["nightscout_api"].encode()
        ).hexdigest()
        assert outgoing[0] == (path, first_secret)
        if hop == 2:
            assert outgoing[1] == (intermediate, first_secret)
        assert (target, first_secret) not in outgoing


async def test_setup_identical_records_and_removal_during_upload(
    tmp_path, household, monkeypatch
):
    readings, _, _, sent, _ = household
    async with running_blueprint(tmp_path, "readings", SOURCES) as hass:
        menu = await hass.config_entries.flow.async_init(
            "carelink", context={"source": "user"}
        )
        screen = await submit(hass, menu, {"next_step_id": "shared"})
        screen = await submit(hass, screen, {})
        screen = await submit(hass, screen, {"patient_key": api.patient_key(FIRST)})
        screen = await submit(hass, screen, {"enable_nightscout": True})
        result = await submit(hass, screen, DESTINATIONS[FIRST])
        entry = result["result"]
        await hass.async_block_till_done()
        assert entry.data["nightscout_path_confirmed"] is True
        assert entry.data["patient_key"] == api.patient_key(FIRST)
        sent.clear()
        # Even two identical events have independent upload histories.
        readings[SECOND]["sgs"] = readings[FIRST]["sgs"]
        readings[SECOND]["markers"] = readings[FIRST]["markers"]
        await add_second(hass, entry, upload=True)
        assert [
            p for p, _, body in sent if body and p.endswith(("/entries", "/treatments"))
        ] == ["/family/api/v1/entries", "/family/api/v1/treatments"]
        sent.clear()
        runtime = hass.data["carelink"][entry.entry_id]["people"]
        gate = asyncio.Event()
        resume = asyncio.Event()
        post = runtime["2"].uploader.post_async

        async def hold(*args, **kwargs):
            gate.set()
            await resume.wait()
            return await post(*args, **kwargs)

        monkeypatch.setattr(runtime["2"].uploader, "post_async", hold)
        async with asyncio.timeout(10):
            refresh = asyncio.create_task(runtime["2"].async_refresh())
            await gate.wait()
            await runtime["1"].async_refresh()
            assert_destinations(sent, {FIRST: ["devicestatus"], SECOND: []})
            screen = await manage(hass, entry, "remove_person")
            removal = asyncio.create_task(finish(hass, screen, {"person": "2"}))
            while entry.entry_id in hass.data["carelink"]:
                await asyncio.sleep(0)
            assert not removal.done()
            resume.set()
            await asyncio.gather(refresh, removal)
        assert not (tmp_path / f"carelink_ns_dedup_{entry.entry_id}_2.json").exists()
        assert (tmp_path / f"carelink_ns_dedup_{entry.entry_id}.json").exists()
        assert "nightscout_path_confirmed" not in entry.data
        assert entry.data["people"]["1"]["nightscout_path_confirmed"] is True


async def test_cancel_during_link_discovery_keeps_selection(
    tmp_path, household, monkeypatch
):
    from custom_components.carelink.config_flow import ConfigFlow

    _, _, _, sent, _ = household
    async with running_blueprint(tmp_path, "readings", SOURCES) as hass:
        entry = await install(hass)
        before = entry.data
        flow = ConfigFlow()
        flow.hass = hass
        flow.context = {"entry_id": entry.entry_id, "source": "reconfigure"}
        await flow.async_step_reconfigure()
        await flow.async_step_add_person()

        async def cancel():
            flow.async_remove()
            return {api.patient_key(SECOND): SECOND}

        monkeypatch.setattr(flow, "_active_links", cancel)
        sent.clear()
        result = await flow.async_step_add_person(
            {"patient_key": api.patient_key(SECOND), "enable_nightscout": False}
        )
        assert result["reason"] == "selection_changed"
        assert not sent and entry.data is before


@pytest.mark.parametrize("status", [429, 503])
async def test_reload_delay(tmp_path, household, status):
    """Retain the first retry hint for a single person while the entry stays loaded."""
    _, responses, _, sent, _ = household
    async with running_blueprint(tmp_path, "readings", SOURCES) as hass:
        entry = await install(hass)
        await add_second(hass, entry, upload=True)
        sent.clear()
        display = responses["/display/message"]

        def reply(request):
            if json.loads(request.content)["patientId"] == FIRST:
                return httpx.Response(status, headers={"Retry-After": "120"})
            return display(request)

        responses["/display/message"] = reply
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state == ConfigEntryState.LOADED
        assert_destinations(sent, {FIRST: [], SECOND: ["devicestatus"]})
        people = hass.data["carelink"][entry.entry_id]["people"]

        def wait_seconds(number):
            timer = people[number]._unsub_refresh.__self__
            return timer.when() - hass.loop.time()

        assert not people["1"].last_update_success and people["2"].last_update_success
        setup_retry = "retry_after" in inspect.signature(ConfigEntryNotReady).parameters
        assert wait_seconds("1") == pytest.approx(120 if setup_retry else 60, abs=1.5)
        assert wait_seconds("2") == pytest.approx(60, abs=1.5)
        responses["/display/message"] = display
        await people["1"].async_refresh()
        assert people["1"].last_update_success
        assert wait_seconds("1") == pytest.approx(60, abs=1.5)


@pytest.mark.parametrize("status", [429, 503])
async def test_shared_login_delay(tmp_path, household, status):
    """The next person must not repeat a throttled account request immediately."""
    _, responses, requests, sent, _ = household
    async with running_blueprint(tmp_path, "readings", SOURCES) as hass:
        entry = await install(hass)
        await add_second(hass, entry, upload=True)
        people = hass.data["carelink"][entry.entry_id]["people"]
        sent.clear()
        requests.clear()
        endpoint = "/links/patients"
        responses[endpoint] = httpx.Response(status, headers={"Retry-After": "120"})
        await asyncio.gather(*(c.async_refresh() for c in people.values()))
        assert [path for path, _ in requests] == [endpoint]
        assert not sent
        assert all(not c.last_update_success for c in people.values())
        if "retry_after" in inspect.signature(UpdateFailed).parameters:
            for coordinator in people.values():
                timer = coordinator._unsub_refresh.__self__
                assert timer.when() - hass.loop.time() == pytest.approx(120, abs=1.5)
