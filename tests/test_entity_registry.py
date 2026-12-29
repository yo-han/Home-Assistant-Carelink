"""Upgrade real Home Assistant registries with synthetic CareLink accounts."""

import asyncio
import inspect
from contextlib import asynccontextmanager, contextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.components.recorder import get_instance, history
from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.core import callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er

from custom_components.carelink.const import (
    CONNECTIVITY_SENSORS,
    COORDINATOR,
    DEVICE_PUMP_SERIAL,
    DOMAIN,
    SENSORS,
)
from custom_components.carelink.entity import CarelinkEntity
from custom_components.carelink.trigger import _attach_alerts

from .blueprints import running_blueprint

SOURCES = {
    "timestamp": "sensor.my_reading_time",
    "delay": "binary_sensor.my_delay",
    "on_reading": [{"event": "test_reading"}],
}
LEGACY_KEYS = {sensor.key for sensor in SENSORS + CONNECTIVITY_SENSORS}
PUMP_KEYS = LEGACY_KEYS | {"pump_suspended", "temp_target", "reading_delayed"}


def account(person, *, disabled_by=None, **settings):
    # Core 2024.12 predates subentries.
    extra = (
        {"subentries_data": []}
        if "subentries_data" in inspect.signature(ConfigEntry).parameters
        else {}
    )
    return ConfigEntry(
        domain=DOMAIN,
        title="Lab",
        data={"scan_interval": 60, "patientId": person, **settings},
        disabled_by=disabled_by,
        version=1,
        minor_version=1,
        source="user",
        options={},
        unique_id=None,
        discovery_keys={},
        **extra,
    )


def snapshot(person, value, minutes=2):
    when = (datetime.now(UTC) - timedelta(minutes=minutes)).isoformat()
    return {
        "firstName": "Identical",
        "lastName": "Name",
        "clientTimeZoneName": "UTC",
        "conduitSerialNumber": f"serial-{person}",
        "lastConduitDateTime": when,
        "conduitInRange": True,
        "sgs": [{"sg": value, "timestamp": when, "sensorState": "NO_ERROR_MESSAGE"}],
    }


@asynccontextmanager
async def installation(tmp_path, clients, *, record=False):
    def create_client(config, config_path, entry_id):
        return clients[config["patientId"]]

    with patch("custom_components.carelink.create_client", create_client):
        async with running_blueprint(
            tmp_path, "readings", SOURCES, record=record
        ) as hass:
            if record:
                await get_instance(hass).async_block_till_done()
            yield hass


@pytest.fixture
def clients():
    clients = {"alpha": AsyncMock(), "beta": AsyncMock()}
    for person, value in (("alpha", 111), ("beta", 222)):
        clients[person].get_recent_data.return_value = snapshot(person, value)
    return clients


def owned(hass, entry):
    return er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)


def pump_rows(hass, entry):
    return [row for row in owned(hass, entry) if row.device_id]


def verify_pump(hass, entry, value):
    assert entry.state == ConfigEntryState.LOADED
    (device,) = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    assert device.identifiers in (
        {(DOMAIN, entry.entry_id)},
        {(DOMAIN, f"serial-{entry.data['patientId']}")},
    )
    rows = {row.unique_id: row for row in pump_rows(hass, entry)}
    prefix = f"carelink_{entry.entry_id}_"
    assert set(rows) == {prefix + key for key in PUMP_KEYS}
    for row in rows.values():
        assert row.device_id == device.id
        assert (hass.states.get(row.entity_id) is None) == row.disabled
    assert hass.states.is_state(rows[prefix + "last_sg_mgdl"].entity_id, str(value))
    return {row.entity_id: row.id for row in rows.values()}


@pytest.mark.parametrize("order", [("alpha", "beta"), ("beta", "alpha")])
async def test_two_entries(tmp_path, clients, caplog, order):
    entries = {person: account(person) for person in clients}
    async with installation(tmp_path, clients) as hass:
        for person in order:
            await hass.config_entries.async_add(entries[person])
        await hass.async_block_till_done()
        alpha, beta = entries.values()
        assert [len(pump_rows(hass, entries[p])) for p in order] == [46, 46]
        first = verify_pump(hass, alpha, 111)
        second = verify_pump(hass, beta, 222)
        assert first.keys().isdisjoint(second)
        before = {key: hass.states.get(key) for key in second}
        clients["alpha"].get_recent_data.return_value = snapshot("alpha", 123, 1)
        await hass.data[DOMAIN][alpha.entry_id][COORDINATOR].async_refresh()
        assert verify_pump(hass, alpha, 123) == first
        assert all(hass.states.get(key) is state for key, state in before.items())
        assert await hass.config_entries.async_reload(alpha.entry_id)
        await hass.async_block_till_done()
        assert verify_pump(hass, alpha, 123) == first
        assert all(hass.states.get(key) is state for key, state in before.items())

        removed, survivor = (entries[p] for p in order)
        await hass.config_entries.async_remove(removed.entry_id)
        await hass.async_block_till_done()
        assert not owned(hass, removed)
        assert not dr.async_entries_for_config_entry(
            dr.async_get(hass), removed.entry_id
        )
        assert verify_pump(hass, survivor, 123 if survivor is alpha else 222) == (
            first if survivor is alpha else second
        )
        assert "does not generate unique IDs" not in caplog.text


@pytest.mark.parametrize(
    ("language", "glucose", "trend"),
    [
        ("de", "Glukose", "Glukosetrend"),
        ("en", "Glucose", "Glucose trend"),
        ("fr", "Glycémie", "Tendance glycémique"),
        ("nl", "Glucose", "Glucosetrend"),
        ("ru", "Глюкоза", "Тенденция изменения глюкозы"),
    ],
)
async def test_device_sections(tmp_path, clients, language, glucose, trend):
    """Two identically named devices keep distinct SugarTV groups in every language."""
    diagnostics = {
        "pump_battery_level",
        "conduit_battery_status",
        "sensor_battery_level",
        "client_timezone",
        "last_update_timestamp",
        "app_model_type",
        "medical_device_manufacturer",
        "medical_device_model_number",
        "medical_device_hardware_revision",
        "medical_device_firmware_revision",
        "medical_device_system_id",
        *(sensor.key for sensor in CONNECTIVITY_SENSORS),
    }
    async with installation(tmp_path, clients) as hass:
        await hass.config.async_update(language=language)
        for person, direction in (("alpha", "UP"), ("beta", "DOWN")):
            clients[person].get_recent_data.return_value["lastSGTrend"] = direction
            entry = account(person)
            await hass.config_entries.async_add(entry)
            await hass.async_block_till_done()
            rows = {row.translation_key: row for row in pump_rows(hass, entry)}
            assert set(rows) == PUMP_KEYS
            for key, row in rows.items():
                assert row.has_entity_name and row.original_name
                assert "Identical Name" not in row.original_name
                assert row.entity_category == (
                    "diagnostic" if key in diagnostics else None
                )
                assert not row.disabled and not row.hidden
            assert rows["last_sg_trend"].original_name == trend
            for key, unit, suffix in (
                ("last_sg_mgdl", "mg/dL", "last_glucose_level_mg_dl"),
                ("last_sg_mmol", "mmol/L", "last_glucose_level_mmol"),
            ):
                row = rows[key]
                assert row.original_name == f"{glucose} ({unit})"
                assert entry.entry_id.lower() not in row.entity_id
                assert "serial" not in row.entity_id
                assert row.entity_id.endswith(suffix)
                prefix = row.entity_id.removesuffix(suffix)
                assert rows["last_sg_trend"].entity_id == prefix + "last_glucose_trend"
                assert (
                    rows["last_sg_timestamp"].entity_id
                    == prefix + "last_glucose_update"
                )
                assert hass.states.is_state(prefix + "last_glucose_trend", direction)


async def test_trend_icons(tmp_path, clients):
    """Update the arrow in place, without deriving a trend or persisting an old arrow."""
    alpha = account("alpha")
    recent = clients["alpha"].get_recent_data
    recent.return_value["lastSGTrend"] = "UP"
    async with installation(tmp_path, clients) as hass:
        await hass.config_entries.async_add(alpha)
        await hass.async_block_till_done()
        coordinator = hass.data[DOMAIN][alpha.entry_id][COORDINATOR]
        registry = er.async_get(hass)
        entity_id = registry.async_get_entity_id(
            "sensor", DOMAIN, f"carelink_{alpha.entry_id}_last_sg_trend"
        )

        def check(state, icon):
            entity = hass.states.get(entity_id)
            assert entity.state == state
            assert entity.attributes["icon"] == f"mdi:{icon}"

        check("UP", "arrow-up")
        assert registry.async_get(entity_id).original_icon == "mdi:help-circle-outline"
        for trend, icon in (
            ("UP_DOUBLE", "chevron-double-up"),
            ("UP_TRIPLE", "chevron-triple-up"),
            ("FLAT", "arrow-right"),
            ("DOWN", "arrow-down"),
            ("DOWN_DOUBLE", "chevron-double-down"),
            ("DOWN_TRIPLE", "chevron-triple-down"),
            ("NONE", "arrow-right"),
            ("UNRECOGNIZED", "help-circle-outline"),
            ("unknown", "help-circle-outline"),
            (None, "help-circle-outline"),
            (" up ", "arrow-up"),
        ):
            recent.return_value = {**snapshot("alpha", 111), "lastSGTrend": trend}
            await coordinator.async_refresh()
            check(trend if trend is not None else "unknown", icon)

        coordinator.async_set_update_error(RuntimeError("offline"))
        check("unavailable", "help-circle-outline")
        recent.return_value = {**snapshot("alpha", 120), "lastSGTrend": "DOWN"}
        await coordinator.async_refresh()
        check("DOWN", "arrow-down")
        recent.return_value = {
            **snapshot("alpha", 120, minutes=121),
            "lastSGTrend": "UP",
        }
        await coordinator.async_refresh()
        check("unavailable", "help-circle-outline")
        recent.return_value = snapshot("alpha", 123)
        await coordinator.async_refresh()
        check("unknown", "help-circle-outline")
        assert await hass.config_entries.async_unload(alpha.entry_id)
        check("unavailable", "help-circle-outline")


def legacy_id(entity):
    """Simulate the previous integration's 43 global and three scoped IDs."""
    key = entity.entity_description.key
    if key in LEGACY_KEYS:
        return f"carelink_{key}"
    return entity._attr_unique_id


@contextmanager
def legacy_registration():
    """Recreate both registry keys used before the upgrade."""

    def device_info(entity):
        return {"identifiers": {(DOMAIN, entity.coordinator.data[DEVICE_PUMP_SERIAL])}}

    with (
        patch.object(CarelinkEntity, "unique_id", property(legacy_id)),
        patch.object(CarelinkEntity, "device_info", property(device_info)),
    ):
        yield


async def test_upgrade_one_entry(tmp_path, clients, caplog):
    """A user-renamed automation source and recorder history survive restart."""
    alpha = account("alpha")
    async with installation(tmp_path, clients, record=True) as hass:
        with legacy_registration():
            await hass.config_entries.async_add(alpha)
            await hass.async_block_till_done()
        registry = er.async_get(hass)
        old = {row.unique_id: row for row in pump_rows(hass, alpha)}
        model = old["carelink_medical_device_model_number"]
        registry.async_update_entity(
            model.entity_id, name="Keep model", icon="mdi:pump"
        )
        mgdl = old["carelink_last_sg_mgdl"].entity_id
        assert hass.states.is_state(mgdl, "111")
        await get_instance(hass).async_block_till_done()
        assert await hass.config_entries.async_unload(alpha.entry_id)
        # Before translations, the integration supplied a full name on this row.
        timestamp = registry.async_get_or_create(
            "sensor",
            DOMAIN,
            "carelink_last_sg_timestamp",
            config_entry=alpha,
            device_id=old["carelink_last_sg_timestamp"].device_id,
            has_entity_name=False,
            translation_key=None,
            original_name="Carelink Identical Name Last glucose update",
        )
        assert timestamp.id == old["carelink_last_sg_timestamp"].id
        registry.async_update_entity(
            timestamp.entity_id,
            new_entity_id=SOURCES["timestamp"],
            name="Keep this name",
            icon="mdi:clock-outline",
        )
        registry.async_update_entity(
            old[f"carelink_{alpha.entry_id}_reading_delayed"].entity_id,
            new_entity_id=SOURCES["delay"],
        )
        registry.async_update_entity_options(mgdl, "sensor", {"display_precision": 0})
        registry.async_update_entity(
            old["carelink_active_insulin"].entity_id,
            disabled_by=er.RegistryEntryDisabler.USER,
        )
        before = {row.entity_id: row.id for row in pump_rows(hass, alpha)}

    clients["alpha"].get_recent_data.return_value = {
        **snapshot("alpha", 124),
        "medicalDeviceFamily": "NGP",
        "pumpModelNumber": "MMT-1884",
        "cgmInfo": {"sensorType": "DURABLE"},
    }
    async with installation(tmp_path, clients, record=True) as hass:
        entry = hass.config_entries.async_get_entry(alpha.entry_id)
        assert verify_pump(hass, entry, 124) == before
        registry = er.async_get(hass)
        upgraded = registry.async_get(model.entity_id)
        assert (upgraded.id, upgraded.device_id, upgraded.name, upgraded.icon) == (
            model.id,
            model.device_id,
            "Keep model",
            "mdi:pump",
        )
        support = hass.states.get(model.entity_id).attributes["feature_support"]
        assert support["sensor_battery_level"] == "supported"
        assert support["pump_suspended"] == "undetermined"
        renamed = registry.async_get(SOURCES["timestamp"])
        assert renamed.has_entity_name
        assert renamed.translation_key == "last_sg_timestamp"
        assert renamed.original_name == "Last glucose update"
        assert (renamed.name, renamed.icon) == ("Keep this name", "mdi:clock-outline")
        assert registry.async_get(mgdl).options["sensor"]["display_precision"] == 0
        assert (
            registry.async_get(old["carelink_active_insulin"].entity_id).disabled_by
            is er.RegistryEntryDisabler.USER
        )
        recorder = get_instance(hass)
        await recorder.async_block_till_done()
        states = await recorder.async_add_executor_job(
            history.get_last_state_changes, hass, 10, mgdl
        )
        assert {"111", "124"} <= {row.state for row in states[mgdl]}
        stored = await recorder.async_add_executor_job(
            history.get_last_state_changes, hass, 10, model.entity_id
        )
        assert "MMT-1884" in {row.state for row in stored[model.entity_id]}
        assert all(
            "feature_support" not in row.attributes for row in stored[model.entity_id]
        )
        events = []

        @callback
        def observe(event):
            events.append(event.event_type)

        hass.bus.async_listen("test_reading", observe)
        clients["alpha"].get_recent_data.return_value = snapshot("alpha", 135, 1)
        await hass.data[DOMAIN][entry.entry_id][COORDINATOR].async_refresh()
        # Core 2024 schedules state changes on the next loop turn.
        await asyncio.sleep(0)
        await hass.async_block_till_done()
        assert events == ["test_reading"]
        assert await hass.config_entries.async_reload(entry.entry_id)
        await hass.async_block_till_done()
        assert verify_pump(hass, entry, 135) == before
        assert "does not generate unique IDs" not in caplog.text


@pytest.mark.parametrize("reverse", [False, True])
async def test_upgrade_collision(tmp_path, clients, caplog, reverse):
    alpha, beta = account("alpha"), account("beta")
    async with installation(tmp_path, clients) as hass:
        with legacy_registration():
            await hass.config_entries.async_add(alpha)
            await hass.config_entries.async_add(beta)
            await hass.async_block_till_done()
        assert caplog.text.count("does not generate unique IDs") == 43
        assert [len(pump_rows(hass, entry)) for entry in (alpha, beta)] == [46, 3]
        caplog.clear()
        before = {row.entity_id: row.id for row in pump_rows(hass, alpha)}
        scoped = {row.entity_id: row.id for row in pump_rows(hass, beta)}
        for entry in (alpha, beta):
            assert await hass.config_entries.async_unload(entry.entry_id)
        for entry in (beta, alpha) if reverse else (alpha, beta):
            assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert verify_pump(hass, alpha, 111) == before
        assert scoped.items() <= verify_pump(hass, beta, 222).items()
        assert "does not generate unique IDs" not in caplog.text


async def test_unowned_or_conflicting_rows(tmp_path, clients, caplog):
    """Do not adopt a stray row, overwrite a scoped row or infer a person by name."""
    alpha = account("alpha")
    async with installation(tmp_path, clients) as hass:
        registry = er.async_get(hass)
        orphan = registry.async_get_or_create(
            "sensor", DOMAIN, "carelink_last_sg_mgdl", suggested_object_id="keep_orphan"
        )
        await hass.config_entries.async_add(alpha)
        assert "could not be matched safely" in caplog.text
        assert "keep_orphan" not in caplog.text
        assert "serial-alpha" not in caplog.text
        assert registry.async_get(orphan.entity_id) == orphan
        assert hass.states.get(orphan.entity_id) is None
        before = verify_pump(hass, alpha, 111)
        assert await hass.config_entries.async_unload(alpha.entry_id)

        (device,) = dr.async_entries_for_config_entry(
            dr.async_get(hass), alpha.entry_id
        )
        duplicate = registry.async_get_or_create(
            "sensor",
            DOMAIN,
            "carelink_last_sg_mmol",
            config_entry=alpha,
            device_id=device.id,
            suggested_object_id="keep_duplicate",
        )
        unknown = registry.async_get_or_create(
            "sensor",
            DOMAIN,
            "carelink_unsupported_key",
            config_entry=alpha,
            device_id=device.id,
        )
        assert await hass.config_entries.async_setup(alpha.entry_id)
        assert registry.async_get(duplicate.entity_id) == duplicate
        assert registry.async_get(unknown.entity_id) == unknown
        assert {key: registry.async_get(key).id for key in before} == before
        assert hass.states.get(duplicate.entity_id) is None
        assert "does not generate unique IDs" not in caplog.text


@pytest.mark.parametrize("foreign", ["entry", "device"])
async def test_foreign_target(tmp_path, clients, caplog, foreign):
    """Check all destinations before migrating any legacy rows."""
    alpha, beta = account("alpha"), account("beta")
    async with installation(tmp_path, clients) as hass:
        with legacy_registration():
            await hass.config_entries.async_add(alpha)
        assert await hass.config_entries.async_unload(alpha.entry_id)
        original = {row.entity_id: row.unique_id for row in pump_rows(hass, alpha)}
        await hass.config_entries.async_add(beta)
        (device,) = dr.async_entries_for_config_entry(dr.async_get(hass), beta.entry_id)
        registry = er.async_get(hass)
        conflict = registry.async_get_or_create(
            "sensor",
            DOMAIN,
            f"carelink_{alpha.entry_id}_last_sg_mgdl",
            config_entry=beta if foreign == "entry" else alpha,
            device_id=device.id if foreign == "device" else None,
            suggested_object_id="keep_private",
        )
        await hass.config_entries.async_setup(alpha.entry_id)
        await hass.async_block_till_done()
        assert registry.async_get(conflict.entity_id) == conflict
        assert {key: registry.async_get(key).unique_id for key in original} == original
        assert hass.states.get(conflict.entity_id) is None
        assert alpha.state == ConfigEntryState.SETUP_ERROR
        assert alpha.entry_id not in hass.data[DOMAIN]
        verify_pump(hass, beta, 222)
        assert "Conflicting CareLink entity ownership" in caplog.text
        assert "keep_private" not in caplog.text
        assert "does not generate unique IDs" not in caplog.text


async def test_mismatched_device(tmp_path, clients, caplog):
    """A contradictory device association must not acquire a new source."""
    alpha, beta = account("alpha"), account("beta")
    async with installation(tmp_path, clients) as hass:
        with legacy_registration():
            await hass.config_entries.async_add(alpha)
        assert await hass.config_entries.async_unload(alpha.entry_id)
        registry = er.async_get(hass)
        legacy = registry.async_get_entity_id("sensor", DOMAIN, "carelink_last_sg_mgdl")
        await hass.config_entries.async_add(beta)
        assert await hass.config_entries.async_unload(beta.entry_id)
        (other_device,) = dr.async_entries_for_config_entry(
            dr.async_get(hass), beta.entry_id
        )
        original = registry.async_update_entity(legacy, device_id=other_device.id)
        assert await hass.config_entries.async_setup(alpha.entry_id)
        assert registry.async_get(legacy) == original
        replacement = registry.async_get_entity_id(
            "sensor", DOMAIN, f"carelink_{alpha.entry_id}_last_sg_mgdl"
        )
        assert replacement != legacy
        assert hass.states.is_state(replacement, "111")
        assert not hass.states.is_state(legacy, "111")
        assert "does not generate unique IDs" not in caplog.text


async def test_upgrade_waits_for_device(tmp_path, clients):
    """An incomplete first poll must not permanently replace a working registry."""
    alpha = account("alpha")
    async with installation(tmp_path, clients) as hass:
        with legacy_registration():
            await hass.config_entries.async_add(alpha)
        assert await hass.config_entries.async_unload(alpha.entry_id)
        before = {row.entity_id: row.id for row in pump_rows(hass, alpha)}
        original = {row.entity_id: row.unique_id for row in pump_rows(hass, alpha)}
        clients["alpha"].get_recent_data.return_value = {}
        await hass.config_entries.async_setup(alpha.entry_id)
        assert alpha.state == ConfigEntryState.SETUP_RETRY
        assert {
            row.entity_id: row.unique_id for row in pump_rows(hass, alpha)
        } == original
        clients["alpha"].get_recent_data.return_value = snapshot("alpha", 120)
        assert await hass.config_entries.async_reload(alpha.entry_id)
        assert verify_pump(hass, alpha, 120) == before
        # A partial reload after migration must retain the original device.
        clients["alpha"].get_recent_data.return_value.pop("conduitSerialNumber")
        assert await hass.config_entries.async_reload(alpha.entry_id)
        assert verify_pump(hass, alpha, 120) == before
        (device,) = dr.async_entries_for_config_entry(
            dr.async_get(hass), alpha.entry_id
        )
        assert device.identifiers == {(DOMAIN, "serial-alpha")}


@pytest.mark.parametrize("serial", [None, " ", "same-phone"])
async def test_distinct_devices_without_unique_serial(tmp_path, clients, serial):
    """Missing or shared phone serials must not join different configurations."""
    alpha, beta = account("alpha"), account("beta")
    for client in clients.values():
        reading = client.get_recent_data.return_value
        reading["conduitSerialNumber"] = serial
        reading["pumpSuspended"] = False
    async with installation(tmp_path, clients) as hass:
        await asyncio.gather(*(hass.config_entries.async_add(e) for e in (alpha, beta)))
        await hass.async_block_till_done()
        first = verify_pump(hass, alpha, 111)
        second = verify_pump(hass, beta, 222)

        def find(entry, key):
            return er.async_get(hass).async_get_entity_id(
                "sensor" if key == "active_notification" else "binary_sensor",
                DOMAIN,
                f"carelink_{entry.entry_id}_{key}",
            )

        mixed = {
            "connection": find(alpha, "binary_sensor_conduit_in_range"),
            "suspension": find(beta, "pump_suspended"),
            "notification": find(alpha, "active_notification"),
        }
        assert all(mixed.values())
        events = []
        detach = _attach_alerts(hass, mixed, lambda change, ctx: events.append(change))
        try:
            clients["beta"].get_recent_data.return_value = {
                **snapshot("beta", 225),
                "pumpSuspended": True,
            }
            await hass.data[DOMAIN][beta.entry_id][COORDINATOR].async_refresh()
            await hass.async_block_till_done()
            assert hass.states.is_state(mixed["suspension"], "on")
            assert not events
        finally:
            detach()
        for entry in (alpha, beta):
            clients[entry.data["patientId"]].get_recent_data.return_value.pop(
                "conduitSerialNumber"
            )
            assert await hass.config_entries.async_reload(entry.entry_id)
        assert verify_pump(hass, alpha, 111) == first
        assert verify_pump(hass, beta, 225) == second
        for entry in (alpha, beta):
            (device,) = dr.async_entries_for_config_entry(
                dr.async_get(hass), entry.entry_id
            )
            assert device.identifiers == {(DOMAIN, entry.entry_id)}


async def test_missing_legacy_identifier_is_not_a_match(tmp_path, clients):
    """A missing identifier cannot prove ownership of a legacy registry row."""
    alpha = account("alpha")
    async with installation(tmp_path, clients) as hass:
        with legacy_registration():
            await hass.config_entries.async_add(alpha)
        assert await hass.config_entries.async_unload(alpha.entry_id)
        device_registry = dr.async_get(hass)
        (device,) = dr.async_entries_for_config_entry(device_registry, alpha.entry_id)
        device_registry.async_update_device(device.id, new_identifiers={(DOMAIN, None)})
        clients["alpha"].get_recent_data.return_value.pop("conduitSerialNumber")
        registry = er.async_get(hass)
        original = {row.entity_id: row for row in pump_rows(hass, alpha)}
        assert len(original) == 46
        await hass.config_entries.async_setup(alpha.entry_id)
        assert alpha.state == ConfigEntryState.SETUP_ERROR
        assert {key: registry.async_get(key) for key in original} == original
