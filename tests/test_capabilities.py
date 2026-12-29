"""Exercise per-person feature support with synthetic replies in Home Assistant."""

from copy import deepcopy

import pytest
from homeassistant.helpers import entity_registry as er

from . import test_multiple_links as links
from .blueprints import running_blueprint
from .pump_780g import battery_events
from .test_alerts_blueprint import SOURCES, alerts, snapshot

service = links.service
household = links.household

MODEL = "medical_device_model_number"
PHONE = "conduit_battery_status"
TRANSMITTER = "sensor_battery_level"
PUMP_BATTERY = "pump_battery_level"
PUMP_RANGE = "binary_sensor_conduit_pump_in_range"
PUMP_LINK = "binary_sensor_pump_comm_state"
SENSOR_RANGE = "binary_sensor_conduit_sensor_in_range"
SENSOR_LINK = "binary_sensor_sensor_comm_state"
RANGE = "binary_sensor_conduit_in_range"
SUPPORT = "feature_support"
PUMP_ONLY = (PUMP_BATTERY, PUMP_RANGE, PUMP_LINK, "pump_suspended", "temp_target")


def pump(**changes):
    return {
        "medicalDeviceFamily": "NGP",
        "pumpModelNumber": "MMT-1884",
        "cgmInfo": {"sensorType": "DURABLE"},
        **changes,
    }


def state(hass, entry, key, slot="1"):
    return hass.states.get(links.sample(hass, entry, slot, key).entity_id)


def guardian():
    return {
        "medicalDeviceFamily": "GUARDIAN",
        "pumpBatteryLevelPercent": 0,
        "pumpCommunicationState": False,
        "conduitMedicalDeviceInRange": False,
        "pumpSuspended": False,
        "pumpBannerState": [],
        "gstCommunicationState": True,
        "conduitSensorInRange": False,
    }


@pytest.mark.parametrize("metadata", [{}, {"medicalDeviceInformation": None}])
async def test_sensor_only_rejects_placeholder_flags(tmp_path, metadata):
    async with alerts(tmp_path, snapshot(-8, **pump(), pumpSuspended=True)) as (
        hass,
        entry,
        poll,
        calls,
    ):
        await poll(snapshot(-7, **guardian(), **metadata))
        assert not calls
        features = state(hass, entry, MODEL).attributes[SUPPORT]
        for key in PUMP_ONLY:
            assert features[key] == "unsupported"
            assert state(hass, entry, key).state == "unknown"
        assert "device_class" not in state(hass, entry, PUMP_BATTERY).attributes
        assert state(hass, entry, SENSOR_LINK).state == "on"
        assert state(hass, entry, SENSOR_RANGE).state == "off"
        assert features[PHONE] == features[TRANSMITTER] == "undetermined"
        await poll(snapshot(-6, "sensor", **guardian(), conduitInRange=False))
        assert sorted(e["change"] for e in calls) == ["lost", "notification"]
        calls.clear()
        await poll(snapshot(-5, **pump(), pumpSuspended=True))
        assert not calls
        assert state(hass, entry, "pump_suspended").state == "on"


@pytest.mark.parametrize(
    "model",
    [
        {"pumpModelNumber": "other"},
        {"medicalDeviceInformation": None, "pumpModelNumber": "MMT-1884"},
        {"medicalDeviceInformation": {"modelNumber": "MMT-1884"}},
        {
            "pumpModelNumber": "MMT-8062",
            "medicalDeviceInformation": {"modelNumber": "MMT-1884"},
        },
    ],
)
async def test_guardian_with_pump_evidence(tmp_path, model):
    initial = snapshot(-3, **guardian(), **model)
    async with alerts(tmp_path, initial) as (hass, entry, poll, calls):
        assert state(hass, entry, PUMP_BATTERY).state == "0"
        support = state(hass, entry, MODEL).attributes[SUPPORT]
        assert support[PUMP_BATTERY] == "supported"
        assert support[PHONE] == support[TRANSMITTER] == "undetermined"
        await poll(dict(initial, pumpSuspended=True))
        assert state(hass, entry, "pump_suspended").state == "on"
        assert not calls


async def test_missing_family_does_not_inherit_standalone_filter(tmp_path):
    async with alerts(tmp_path, snapshot(-5, **guardian())) as (
        hass,
        entry,
        poll,
        calls,
    ):
        unknown = snapshot(-4, **guardian())
        del unknown["medicalDeviceFamily"]
        await poll(unknown)
        assert state(hass, entry, PUMP_BATTERY).state == "0"
        assert state(hass, entry, "pump_suspended").state == "off"
        await poll(snapshot(-3, **guardian()))
        assert state(hass, entry, PUMP_BATTERY).state == "unknown"
        assert not calls


async def test_ambiguous_model_does_not_hide_delayed_notification(tmp_path):
    conflict = pump(medicalDeviceInformation={"modelNumber": "other"})
    async with alerts(tmp_path, snapshot(-8, **conflict)) as (_, _, poll, calls):
        await poll(snapshot(-6, **conflict))
        delayed = snapshot(-7, "delayed", **conflict)
        await poll(
            dict(delayed, lastConduitDateTime=snapshot(-5)["lastConduitDateTime"])
        )
        assert [e["change"] for e in calls] == ["notification"]


@pytest.mark.parametrize(
    ("initial", "interim", "final", "switched"),
    [
        (
            pump(),
            pump(medicalDeviceInformation={"modelNumber": "other"}),
            pump(),
            False,
        ),
        (
            pump(),
            pump(medicalDeviceInformation={"modelNumber": "other"}),
            pump(pumpModelNumber="MMT-8062"),
            True,
        ),
        (guardian(), {}, guardian(), False),
        (guardian(), {"medicalDeviceFamily": None}, guardian(), False),
        (guardian(), {"pumpModelNumber": "MMT-1884"}, guardian(), True),
        ({"pumpModelNumber": "MMT-1884"}, {}, guardian(), True),
    ],
)
async def test_alarm_confirmation_across_partial_reports(
    tmp_path, initial, interim, final, switched
):
    async with alerts(tmp_path, snapshot(-10, **initial)) as (hass, entry, poll, calls):
        pending = snapshot(
            -8, "one", **initial, notificationHistory={"clearedNotifications": []}
        )
        await poll(pending)
        gap = snapshot(-7, **interim)
        if "pumpModelNumber" in interim:
            gap["pumpSuspended"] = True
        else:
            del gap["pumpSuspended"]
        await poll(gap)
        assert not calls
        for minute in (-6, -5):
            confirmed = snapshot(
                -8,
                "one",
                **final,
                lastConduitDateTime=snapshot(minute)["lastConduitDateTime"],
            )
            await poll(confirmed)
        support = state(hass, entry, MODEL).attributes[SUPPORT]
        assert [e["change"] for e in calls] == ([] if switched else ["notification"])
        assert support["active_notification"] == (
            "undetermined" if switched else "supported"
        )


async def test_support_scoped_to_each_link(tmp_path, household):
    readings, responses, requests, sent, _ = household
    first, second = readings[links.FIRST], readings[links.SECOND]
    first.update(pump(), medicalDeviceInformation={"modelNumber": "MMT-1884"})
    second.update(guardian())
    del second["medicalDeviceInformation"], second["pumpModelNumber"]
    second["pumpBannerState"] = [{"type": "TEMP_TARGET", "timeRemaining": 30}]
    async with running_blueprint(tmp_path, "alerts", SOURCES) as hass:
        entry = await links.install(hass)
        await links.add_second(hass, entry)
        registry = er.async_get(hass)
        row = links.sample(hass, entry, "2", "pump_suspended")
        registry.async_update_entity(
            row.entity_id, name="Second status", icon="mdi:pump"
        )
        disabled = links.sample(hass, entry, "2", "active_insulin")
        registry.async_update_entity(
            disabled.entity_id, disabled_by=er.RegistryEntryDisabler.USER
        )

        def identity():
            return {
                r.entity_id: (
                    r.unique_id,
                    r.id,
                    r.device_id,
                    r.name,
                    r.icon,
                    r.disabled_by,
                )
                for r in links.owned(hass, entry)
            }

        original = identity()
        settings = deepcopy(dict(entry.data))
        assert len(original) == 96
        assert (
            row.device_id != links.sample(hass, entry, "1", "pump_suspended").device_id
        )

        def check():
            assert identity() == original
            assert settings == entry.data
            assert state(hass, entry, PHONE).state == "100"
            assert state(hass, entry, MODEL).attributes[SUPPORT][PHONE] == "supported"
            assert (
                state(hass, entry, MODEL, "2").attributes[SUPPORT][PHONE]
                == "undetermined"
            )
            for key in PUMP_ONLY:
                assert state(hass, entry, key, "2").state == "unknown"
            assert state(hass, entry, "last_sg_mgdl", "2").state == "222"

        check()
        one, two = hass.data["carelink"][entry.entry_id]["people"].values()
        endpoint = "/display/message"
        healthy = responses[endpoint]
        before = sum(path == endpoint for path, _ in requests)
        responses[endpoint] = 503
        await two.async_refresh()
        assert state(hass, entry, MODEL, "2").state == "unavailable"
        assert state(hass, entry, PHONE).state == "100"
        responses[endpoint] = healthy
        await two.async_refresh()
        check()
        assert sum(path == endpoint for path, _ in requests) - before == 2
        # Swapping the first source also exercises the post-upload countdown.
        first.update(guardian())
        first["sgs"][0]["sg"] = 113
        first["pumpBannerState"] = second["pumpBannerState"]
        del first["medicalDeviceInformation"], first["pumpModelNumber"]
        sent.clear()
        await one.async_refresh()
        assert state(hass, entry, "temp_target").state == "unknown"
        assert "time_remaining" not in state(hass, entry, "temp_target").attributes
        assert (
            state(hass, entry, MODEL).attributes[SUPPORT]["temp_target"]
            == "unsupported"
        )
        assert [(path, body["sgv"]) for path, _, body in sent if body] == [
            ("/Family/api/v1/entries", 113)
        ]
        assert not any(SUPPORT in str(payload) for _, _, payload in sent)
        first.update(pump(), medicalDeviceInformation={"modelNumber": "MMT-1884"})
        first["pumpBannerState"] = []
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        check()
        assert hass.states.get(disabled.entity_id) is None

        # Identical devices must not share past evidence for a missing flag.
        one, two = hass.data["carelink"][entry.entry_id]["people"].values()
        second.update(pump(), medicalDeviceInformation={"modelNumber": "MMT-1884"})
        del second["pumpCommunicationState"]
        await one.async_refresh()
        await two.async_refresh()
        assert state(hass, entry, MODEL).attributes[SUPPORT][PUMP_LINK] == "supported"
        assert (
            state(hass, entry, MODEL, "2").attributes[SUPPORT][PUMP_LINK]
            == "undetermined"
        )
        assert state(hass, entry, PUMP_LINK, "2").state == "unknown"


async def test_temporary_gaps_and_recovery(tmp_path):
    device = pump()
    async with alerts(tmp_path, snapshot(-12, **device)) as (hass, entry, poll, calls):

        def features():
            return state(hass, entry, MODEL).attributes[SUPPORT]

        assert features() == {
            PHONE: "supported",
            TRANSMITTER: "supported",
            PUMP_BATTERY: "undetermined",
            PUMP_RANGE: "undetermined",
            PUMP_LINK: "undetermined",
            SENSOR_RANGE: "undetermined",
            SENSOR_LINK: "undetermined",
            RANGE: "supported",
            "pump_suspended": "supported",
            "temp_target": "undetermined",
            "last_alarm": "undetermined",
            "active_notification": "undetermined",
        }
        assert state(hass, entry, PHONE).state == "unknown"
        assert state(hass, entry, PHONE).attributes["device_class"] == "battery"
        full = snapshot(
            -11,
            "alarm",
            **device,
            pumpBatteryLevelPercent=0,
            conduitBatteryLevel=0,
            gstBatteryLevel=0,
            pumpCommunicationState=True,
            gstCommunicationState=True,
            conduitMedicalDeviceInRange=True,
            conduitSensorInRange=False,
            pumpBannerState=[{"type": "TEMP_TARGET", "timeRemaining": 30}],
        )
        await poll(full)
        assert set(features().values()) == {"supported"}
        assert state(hass, entry, SENSOR_RANGE).state == "off"
        assert state(hass, entry, PUMP_BATTERY).state == "0"
        assert [event["change"] for event in calls] == ["notification"]
        calls.clear()
        gap = snapshot(-10, **device, pumpSuspended=0, conduitInRange="false")
        await poll(gap)
        assert set(features().values()) == {"supported"}
        assert all(state(hass, entry, key).state == "unknown" for key in features())
        assert "time_remaining" not in state(hass, entry, "temp_target").attributes
        await poll(None)
        assert state(hass, entry, MODEL).state == "unavailable"
        assert state(hass, entry, "pump_suspended").state == "unavailable"
        await poll(snapshot(-9, **device, pumpSuspended=True, conduitInRange=False))
        assert not calls
        assert set(features().values()) == {"supported"}
        await poll(snapshot(-8, **device))
        assert sorted(event["change"] for event in calls) == ["restored", "resumed"]


@pytest.mark.parametrize(
    "missing", ["medicalDeviceFamily", "pumpModelNumber", "cgmInfo"]
)
async def test_incomplete_metadata_preserves_status_changes(tmp_path, missing):
    initial = snapshot(-8, **pump(), pumpCommunicationState=True)
    async with alerts(tmp_path, initial) as (hass, entry, poll, calls):
        gap = snapshot(-7, **pump(), pumpSuspended=True, gstBatteryLevel=50)
        del gap[missing]
        await poll(gap)
        assert [e["change"] for e in calls] == ["suspended"]
        support = state(hass, entry, MODEL).attributes[SUPPORT]
        assert support[PUMP_LINK] == "supported"
        assert support[TRANSMITTER] == "undetermined"
        assert state(hass, entry, TRANSMITTER).state == "unknown"
        await poll(snapshot(-6, **pump()))
        assert [e["change"] for e in calls] == ["suspended", "resumed"]
        await poll(gap | {"lastConduitDateTime": snapshot(-5)["lastConduitDateTime"]})
        await poll(snapshot(-4, **pump(cgmInfo={"sensorType": "DISPOSABLE"})))
        assert [e["change"] for e in calls] == ["suspended", "resumed", "suspended"]
        assert (
            state(hass, entry, MODEL).attributes[SUPPORT][PUMP_LINK] == "undetermined"
        )


async def test_device_change_starts_a_new_status_sequence(tmp_path):
    async with alerts(tmp_path, snapshot(-12, **pump())) as (hass, entry, poll, calls):
        for minute, device in (
            (-11, pump(cgmInfo={"sensorType": "DISPOSABLE"})),
            (-9, pump(pumpModelNumber="other")),
            (-7, pump(medicalDeviceInformation={"modelNumber": "MMT-1885"})),
        ):
            await poll(
                snapshot(minute, **device, pumpSuspended=True, conduitInRange=False)
            )
            assert calls == []
            support = state(hass, entry, MODEL).attributes[SUPPORT]
            assert support[TRANSMITTER] == (
                "unsupported" if minute == -11 else "undetermined"
            )
            assert support[PHONE] == ("supported" if minute == -11 else "undetermined")
            assert state(hass, entry, "pump_suspended").state == "on"
            await poll(snapshot(minute + 1, **device))
            if minute != -7:
                assert sorted(e["change"] for e in calls) == ["restored", "resumed"]
            else:
                assert not calls
            calls.clear()


async def test_unknown_model_uses_independent_evidence(tmp_path):
    device = {"pumpModelNumber": "other", "appModelType": "Guardian"}
    initial = snapshot(
        -10,
        **device,
        pumpCommunicationState="false",
        gstCommunicationState=False,
        pumpBatteryLevelPercent=10,
        gstBatteryLevel=75,
        conduitBatteryLevel=50,
        pumpBannerState=[{}],
    )
    async with alerts(tmp_path, initial) as (hass, entry, poll, calls):
        support = state(hass, entry, MODEL).attributes[SUPPORT]
        for key in (PUMP_LINK, PHONE, TRANSMITTER, "temp_target"):
            assert support[key] == "undetermined"
            assert state(hass, entry, key).state == "unknown"
        for key in (PUMP_BATTERY, SENSOR_LINK, RANGE, "pump_suspended"):
            assert support[key] == "supported"
        assert state(hass, entry, SENSOR_LINK).state == "off"
        await poll(
            snapshot(-9, **device, notificationHistory={"clearedNotifications": []})
        )
        assert state(hass, entry, MODEL).attributes[SUPPORT][SENSOR_LINK] == "supported"
        assert state(hass, entry, SENSOR_LINK).state == "unknown"
        assert not calls


async def test_old_reports_cannot_create_support_or_alarms(tmp_path):
    async with alerts(tmp_path, snapshot(-5, **pump())) as (hass, entry, poll, calls):
        for minute in (-125, 10, -8):
            await poll(
                snapshot(
                    minute,
                    "old",
                    **pump(),
                    pumpCommunicationState=True,
                    pumpSuspended=True,
                    conduitInRange=False,
                )
            )
            assert not calls
            if minute == -125:
                assert state(hass, entry, MODEL).state == "unavailable"
                assert (
                    state(hass, entry, "last_alarm").state
                    == snapshot(minute)["lastConduitDateTime"]
                )
            else:
                assert state(hass, entry, PUMP_LINK).state == "unknown"
                assert state(hass, entry, "pump_suspended").state == "unknown"
        await poll(snapshot(-4, **pump()))
        support = state(hass, entry, MODEL).attributes[SUPPORT]
        assert support[PUMP_LINK] == support["active_notification"] == "undetermined"
        assert not calls
        await poll(snapshot(-3, "new", **pump(), pumpCommunicationState=False))
        assert [e["change"] for e in calls] == ["notification"]


async def test_switch_does_not_replay_previous_alarm(tmp_path):
    async with alerts(tmp_path, snapshot(-8, **pump())) as (hass, entry, poll, calls):
        device = pump(pumpModelNumber="other")
        previous = snapshot(-12, "earlier", **device)
        await poll(snapshot(-7, **device))
        for minute in (-6, -5):
            await poll(
                dict(
                    previous,
                    lastConduitDateTime=snapshot(minute)["lastConduitDateTime"],
                )
            )
            assert (
                state(hass, entry, "last_alarm").state
                == previous["lastConduitDateTime"]
            )
            assert (
                state(hass, entry, MODEL).attributes[SUPPORT]["active_notification"]
                == "undetermined"
            )
            assert not calls
        await poll(snapshot(-4, "fresh", **device))
        await poll(snapshot(-4, "fresh", **device))
        assert [e["change"] for e in calls] == ["notification"]


async def test_battery_triggers_ignore_unreliable_reports(tmp_path):
    def report(minute, level):
        return snapshot(
            minute,
            **pump(),
            pumpBatteryLevelPercent=level,
            conduitBatteryLevel=level,
            gstBatteryLevel=level,
        )

    async with alerts(tmp_path, report(-6, 25)) as (hass, entry, poll, _):
        device = links.sample(hass, entry, "1", PUMP_BATTERY).device_id
        keys = (PUMP_BATTERY, PHONE, TRANSMITTER)
        async with battery_events(hass, device) as hits:
            for minute in (-9, 10, -125):
                await poll(report(minute, 12))
                assert not hits
                expected = "unavailable" if minute == -125 else "unknown"
                assert all(state(hass, entry, key).state == expected for key in keys)
                await poll(report(-6, 25))
            await poll(report(-5, 12))
            assert sorted(hits) == sorted(
                state(hass, entry, key).entity_id for key in keys
            )
            hits.clear()
            await poll(report(-4, 50))
            await poll(snapshot(-3, **guardian(), medicalDeviceInformation=None))
            assert state(hass, entry, PUMP_BATTERY).state == "unknown"
            assert not hits
