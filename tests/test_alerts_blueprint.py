"""Run CareLink polls and the shipped alert automation in Home Assistant."""

import inspect
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest
import voluptuous as vol
from homeassistant.components.automation.helpers import async_get_blueprints
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.selector import validate_selector
from homeassistant.util.yaml import load_yaml_dict

from custom_components.carelink.const import COORDINATOR, DOMAIN
from custom_components.carelink.trigger import TRIGGER_SCHEMA

from .blueprints import running_blueprint

SOURCES = {
    "connection": "binary_sensor.lab_connection",
    "suspension": "binary_sensor.lab_suspension",
    "notification": "sensor.lab_notification",
}
ACTIONS = {
    f"on_{change}": [
        {
            "action": "notify.test",
            "data": {"message": "{{ alert_message }}", "change": change},
        }
    ]
    for change in ("lost", "restored", "suspended", "resumed", "notification")
}
NOW = datetime.now(UTC).replace(microsecond=0)


def snapshot(minutes=0, guid=None, *, cleared=False, **fields):
    """Report the same fault for different occurrences, with synthetic private data."""
    when = (NOW + timedelta(minutes=minutes)).isoformat()
    raw = {
        "firstName": "Private",
        "lastName": "Sample",
        "conduitSerialNumber": "device-sample",
        "clientTimeZoneName": "UTC",
        "lastConduitDateTime": when,
        "conduitInRange": True,
        "pumpSuspended": False,
    }
    if guid is not None:
        raw["lastAlarm"] = {"dateTime": when, "GUID": guid, "faultId": 820}
        raw["notificationHistory"] = {
            "clearedNotifications": [
                {"dateTime": when, "referenceGUID": guid if cleared else "another"}
            ]
        }
    return raw | fields


@asynccontextmanager
async def alerts(tmp_path, initial, *, actions=ACTIONS, sources=SOURCES):
    """Only replace the network client, using a real coordinator and entities."""
    async with running_blueprint(tmp_path, "alerts", sources | actions) as hass:
        # Core 2024.12 predates config subentries.
        extra = (
            {"subentries_data": []}
            if "subentries_data" in inspect.signature(ConfigEntry).parameters
            else {}
        )
        entry = ConfigEntry(
            domain=DOMAIN,
            title="Lab",
            data={"scan_interval": 60},
            version=1,
            minor_version=1,
            source="user",
            options={},
            unique_id="lab",
            discovery_keys={},
            **extra,
        )
        calls = []

        @callback
        def observe(call):
            calls.append(dict(call.data))

        hass.services.async_register("notify", "test", observe)
        client = AsyncMock()
        client.get_recent_data.return_value = initial

        async def poll(raw):
            client.get_recent_data.return_value = raw
            await hass.data[DOMAIN][entry.entry_id][COORDINATOR].async_refresh()
            await hass.async_block_till_done()

        with patch("custom_components.carelink.create_client", return_value=client):
            await hass.config_entries.async_add(entry)
            # Rename real registry rows, preserving their entry and device ownership.
            registry = er.async_get(hass)
            for entity_id, key in (
                (SOURCES["connection"], "binary_sensor_conduit_in_range"),
                (SOURCES["suspension"], "pump_suspended"),
                (SOURCES["notification"], "active_notification"),
                ("binary_sensor.lab_exercise", "temp_target"),
            ):
                old_id = registry.async_get_entity_id(
                    entity_id.split(".")[0], DOMAIN, f"carelink_{entry.entry_id}_{key}"
                )
                registry.async_update_entity(old_id, new_entity_id=entity_id)

            await hass.async_block_till_done()
            assert entry.state == ConfigEntryState.LOADED
            assert all(hass.states.get(key) for key in SOURCES.values())
            assert calls == []
            try:
                yield hass, entry, poll, calls
            finally:
                await hass.config_entries.async_unload(entry.entry_id)


async def test_confirmed_changes_only(tmp_path):
    async with alerts(tmp_path, snapshot()) as (hass, entry, poll, calls):
        for name in ("connection", "suspension"):
            hass.states.async_set(SOURCES[name], "off", {"restored": True})
        await poll(snapshot(pumpSuspended=True))
        assert not calls
        missing = snapshot()
        del missing["conduitInRange"], missing["pumpSuspended"]
        await poll(missing)
        await poll(snapshot(conduitInRange=False, pumpSuspended=True))
        await poll(None)
        await poll(snapshot())
        await poll(snapshot(-120, conduitInRange=False, pumpSuspended=True))
        await poll(snapshot())
        assert calls == []

        await poll(snapshot(conduitInRange=False, pumpSuspended=True))
        await poll(snapshot(conduitInRange=False, pumpSuspended=True))
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        await poll(snapshot())
        assert sorted(calls, key=lambda call: call["change"]) == [
            {"change": "lost", "message": "CareLink connection lost."},
            {"change": "restored", "message": "CareLink connection restored."},
            {"change": "resumed", "message": "CareLink reports pump resumed."},
            {"change": "suspended", "message": "CareLink reports pump suspended."},
        ]


async def test_distinct_active_notifications(tmp_path):
    async with alerts(tmp_path, snapshot(-10, "initial")) as (hass, entry, poll, calls):
        notice = {"change": "notification", "message": "New CareLink notification."}
        await poll(snapshot(-10, "initial"))
        await poll(snapshot(-9, "first"))
        assert calls == [notice]
        await poll(snapshot(-9, "first"))
        await poll(snapshot(-9, "first", cleared=True))
        await poll(snapshot(-9, "first"))
        await poll(snapshot(-10, "initial"))
        await poll(snapshot(-9, "first"))
        await poll(None)
        await poll(snapshot(-9, "first"))
        assert calls == [notice]

        await poll(snapshot(-8, "second"))
        await poll(snapshot(-7, "third"))
        await poll(snapshot(-8, "second", lastConduitDateTime=NOW.isoformat()))
        await poll(snapshot(-7, "third"))
        await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        await hass.services.async_call("automation", "reload", blocking=True)
        await hass.async_block_till_done()
        await poll(snapshot(-7, "third"))
        assert calls == [notice] * 3

        await poll(snapshot(-6, "fourth", lastConduitDateTime=None))
        await poll(
            snapshot(
                -6, "fourth", lastConduitDateTime=snapshot(-120)["lastConduitDateTime"]
            )
        )
        await poll(
            snapshot(
                -6, "fourth", lastConduitDateTime=snapshot(-8)["lastConduitDateTime"]
            )
        )
        assert calls == [notice] * 3
        await poll(snapshot(-6, "fourth"))
        await poll(snapshot(-6, "fourth"))
        assert calls == [notice] * 4


async def test_unconfirmed_notifications(tmp_path):
    async with alerts(tmp_path, snapshot(-5)) as (_hass, _entry, poll, calls):
        await poll(snapshot(-4, "cleared", cleared=True))
        await poll(snapshot(-3, "invalid", notificationHistory={}))
        await poll(snapshot(-2, ""))
        invalid = snapshot(-2, "incomplete")
        invalid["notificationHistory"]["clearedNotifications"][0]["referenceGUID"] = (
            None
        )
        await poll(invalid)
        await poll(snapshot(5, "future"))
        assert calls == []
        await poll(snapshot(-1, "new", notificationHistory={}))
        assert calls == []
        await poll(snapshot(-1, "new"))
        assert calls == [
            {"change": "notification", "message": "New CareLink notification."}
        ]


async def test_no_default_actions(tmp_path):
    async with alerts(tmp_path, snapshot(-1), actions={}) as (
        hass,
        _entry,
        poll,
        calls,
    ):
        blueprint = await async_get_blueprints(hass).async_get_blueprint(
            "carelink/alerts.yaml"
        )
        assert blueprint.validate() is None
        for key in SOURCES:
            assert "entity" in blueprint.inputs[key]["selector"]
        for key in ACTIONS:
            assert "action" in blueprint.inputs[key]["selector"]
            assert blueprint.inputs[key]["default"] == []

        services = []

        @callback
        def capture(event):
            services.append(event.data["service"])

        hass.bus.async_listen("call_service", capture)
        await poll(snapshot(0, "new", conduitInRange=False, pumpSuspended=True))
        await poll(snapshot())
        assert calls == []
        assert services == []


async def test_notification_trigger_keeps_alarm_private(tmp_path):
    action = {
        "on_notification": [
            {"action": "notify.test", "data": {"payload": "{{ trigger }}"}}
        ]
    }
    async with alerts(tmp_path, snapshot(-3), actions=action) as (
        _hass,
        _entry,
        poll,
        calls,
    ):
        await poll(snapshot(-2, "private-alarm", pumpSuspended=True))
        assert calls == [
            {
                "payload": {
                    "id": "0",
                    "idx": "0",
                    "alias": None,
                    "platform": "carelink",
                    "change": "notification",
                    "description": "CareLink notification",
                }
            }
        ]


async def test_mixed_devices_do_not_run_actions(tmp_path):
    sources = SOURCES | {"suspension": "binary_sensor.other_pump"}
    async with alerts(tmp_path, snapshot(-1), sources=sources) as (
        hass,
        entry,
        poll,
        calls,
    ):
        other = dr.async_get(hass).async_get_or_create(
            config_entry_id=entry.entry_id,
            identifiers={(DOMAIN, "other")},
        )
        other_sensor = er.async_get(hass).async_get_or_create(
            "binary_sensor",
            DOMAIN,
            "other_suspension",
            device_id=other.id,
            config_entry=entry,
            suggested_object_id="other_pump",
        )
        assert other_sensor.entity_id == sources["suspension"]
        hass.states.async_set(other_sensor.entity_id, "off")
        hass.states.async_set(other_sensor.entity_id, "on")
        await poll(snapshot(0, "new", conduitInRange=False))
        assert not calls


async def test_unrelated_states_are_ignored(tmp_path):
    async with alerts(tmp_path, snapshot(-1)) as (hass, _entry, poll, calls):
        for state in ("off", "on", "off"):
            hass.states.async_set("binary_sensor.other_connection", state)
            hass.states.async_set("binary_sensor.other_suspension", state)
        hass.states.async_set(
            "sensor.other_notification", NOW.isoformat(), {"GUID": "other"}
        )
        await hass.async_block_till_done()
        assert not calls
        await poll(snapshot(conduitInRange=False))
        assert calls == [{"change": "lost", "message": "CareLink connection lost."}]


async def test_same_timestamp_different_occurrences(tmp_path):
    async with alerts(tmp_path, snapshot(-2)) as (_, _, poll, calls):
        for guid in ("first", "second", "first", "second"):
            await poll(snapshot(-1, guid))
        await poll(snapshot(0, "second"))
        assert (
            calls
            == [{"change": "notification", "message": "New CareLink notification."}] * 2
        )


async def test_connection_cannot_report_suspension(tmp_path):
    sources = SOURCES | {"suspension": SOURCES["connection"]}
    async with alerts(tmp_path, snapshot(-1), sources=sources) as (_, _, poll, calls):
        await poll(snapshot(conduitInRange=False))
        assert calls == [{"change": "lost", "message": "CareLink connection lost."}]


async def test_temp_target_cannot_report_suspension(tmp_path):
    target_id = "binary_sensor.lab_exercise"
    sources = SOURCES | {"suspension": target_id}
    async with alerts(tmp_path, snapshot(-5, pumpBannerState=[]), sources=sources) as (
        hass,
        _entry,
        poll,
        calls,
    ):
        assert hass.states.is_state(target_id, "off")
        await poll(
            snapshot(-3, pumpBannerState=[{"type": "TEMP_TARGET", "timeRemaining": 90}])
        )
        assert hass.states.is_state(target_id, "on")
        await poll(snapshot(-1, pumpBannerState=[]))
        assert hass.states.is_state(target_id, "off")
        assert calls == []
        await poll(snapshot(conduitInRange=False))
        assert calls == [{"change": "lost", "message": "CareLink connection lost."}]


async def test_partial_snapshot_has_no_alarm(tmp_path, caplog):
    async with alerts(tmp_path, snapshot(-3)) as (hass, entry, poll, calls):
        coordinator = hass.data[DOMAIN][entry.entry_id][COORDINATOR]
        partial = dict(coordinator.data)
        for key in (
            "last_alarm",
            "last_alarm_attributes",
            "active_notification",
            "active_notification_attributes",
        ):
            del partial[key]
        coordinator.async_set_updated_data(partial)
        await hass.async_block_till_done()
        assert hass.states.is_state(SOURCES["notification"], "unknown")
        assert not calls
        assert not [record for record in caplog.records if record.levelno >= 40]
        await poll(snapshot(-1, "new"))
        assert calls == [
            {"change": "notification", "message": "New CareLink notification."}
        ]


def test_alert_trigger_description():
    path = (
        Path(__file__).resolve().parents[1] / "custom_components/carelink/triggers.yaml"
    )
    fields = load_yaml_dict(str(path))["_"]["fields"]
    assert "alerts" in fields["type"]["selector"]["select"]["options"]
    config = {"platform": DOMAIN, "type": "alerts", **SOURCES}
    assert TRIGGER_SCHEMA(config)["type"] == "alerts"
    for key in SOURCES:
        validate_selector(fields[key]["selector"])
        # The shared description must never demand inputs from both blueprints.
        assert not fields[key].get("required")
        with pytest.raises(vol.Invalid):
            TRIGGER_SCHEMA({k: v for k, v in config.items() if k != key})


@pytest.mark.parametrize(
    "history", [{"clearedNotifications": []}, {"clearedNotifications": None}, {}]
)
async def test_alarm_confirmed_after_incomplete_history(tmp_path, history):
    async with alerts(tmp_path, snapshot(-10)) as (_, _, poll, calls):
        await poll(snapshot(-8, "first", notificationHistory=history))
        assert not calls
        for minutes in (-7, -6):
            await poll(
                snapshot(
                    -8,
                    "first",
                    lastConduitDateTime=snapshot(minutes)["lastConduitDateTime"],
                )
            )
        assert [call["change"] for call in calls] == ["notification"]


@pytest.mark.parametrize("minutes", [-9, 10])
async def test_ignore_unreliable_status_before_new_poll(tmp_path, minutes):
    async with alerts(tmp_path, snapshot(-5)) as (_, _, poll, calls):
        await poll(snapshot(minutes, conduitInRange=False, pumpSuspended=True))
        await poll(snapshot(-4))
        assert not calls
        await poll(snapshot(-3, conduitInRange=False, pumpSuspended=True))
        assert sorted(call["change"] for call in calls) == ["lost", "suspended"]


@pytest.mark.parametrize("old_baseline", [True, False])
async def test_missing_status_advances_the_report_time(tmp_path, old_baseline):
    """Stale responses cannot establish a baseline after missing flags."""
    async with alerts(tmp_path, snapshot(-10)) as (_, _, poll, calls):
        missing = snapshot(-5)
        del missing["conduitInRange"], missing["pumpSuspended"]
        await poll(missing)
        if old_baseline:
            await poll(snapshot(-9))
        await poll(snapshot(-8, conduitInRange=False, pumpSuspended=True))
        await poll(snapshot(-4))
        assert not calls
        await poll(snapshot(-3, conduitInRange=False, pumpSuspended=True))
        assert sorted(call["change"] for call in calls) == ["lost", "suspended"]


async def test_unknown_still_breaks_a_sequence_on_an_old_report(tmp_path):
    async with alerts(tmp_path, snapshot(-5)) as (_, _, poll, calls):
        await poll(snapshot(-7, conduitInRange=None, pumpSuspended=None))
        await poll(snapshot(-4, conduitInRange=False, pumpSuspended=True))
        assert not calls
        await poll(snapshot(-3))
        assert sorted(call["change"] for call in calls) == ["restored", "resumed"]
