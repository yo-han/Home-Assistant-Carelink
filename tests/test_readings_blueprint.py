"""Exercise the CareLink readings blueprint through Home Assistant."""

import asyncio
from pathlib import Path

from homeassistant.config_entries import ConfigEntryDisabler
from homeassistant.core import callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.selector import validate_selector
from homeassistant.util.yaml import load_yaml_dict

from .blueprints import running_blueprint
from .test_entity_registry import account

TIMESTAMP = "sensor.test_last_glucose_update"
DELAY = "binary_sensor.test_reading_delayed"
SOURCES = {"timestamp": TIMESTAMP, "delay": DELAY}
ACTIONS = {
    "on_reading": [{"event": "test_reading"}],
    "on_delay": [{"event": "test_delay"}],
    "on_recovery": [{"event": "test_recovery"}],
}


def observe(hass, events):
    @callback
    def capture(event):
        events.append(event.event_type)

    for name in ("test_reading", "test_delay", "test_recovery"):
        hass.bus.async_listen(name, capture)


async def update(hass, timestamp, delay):
    registry = er.async_get(hass)
    if not registry.async_get(TIMESTAMP):
        # Supply a device for the two synthetic states without starting a client.
        entry = account("sample", disabled_by=ConfigEntryDisabler.USER)
        await hass.config_entries.async_add(entry)
        device = dr.async_get(hass).async_get_or_create(
            config_entry_id=entry.entry_id, identifiers={("carelink", "test")}
        )
        for source in (TIMESTAMP, DELAY):
            domain, label = source.split(".")
            registry.async_get_or_create(
                domain,
                "carelink",
                label,
                config_entry=entry,
                device_id=device.id,
                suggested_object_id=label,
            )
    hass.states.async_set(TIMESTAMP, timestamp)
    hass.states.async_set(DELAY, delay)
    # Core 2024 schedules its state-change callbacks on the next loop turn.
    await asyncio.sleep(0)
    await hass.async_block_till_done()


async def test_newest_reading_only(tmp_path):
    events = []
    async with running_blueprint(tmp_path, "readings", SOURCES | ACTIONS) as hass:
        observe(hass, events)
        hass.states.async_set("sensor.test_glucose", "100")
        await update(hass, "2024-01-15T12:00:00Z", "off")
        assert events == []
        await update(hass, "2024-01-15T12:05:00Z", "off")
        assert events == ["test_reading"]
        await update(hass, "2024-01-15T12:05:00Z", "off")
        await update(hass, "2024-01-15T11:40:00Z", "on")
        await update(hass, "2024-01-15T12:04:00Z", "off")
        await update(hass, "2024-01-15T12:05:00Z", "off")
        assert events == ["test_reading"]
        await update(hass, "2024-01-15T12:10:00Z", "off")
        assert events == ["test_reading", "test_reading"]


async def test_restart_during_delay(tmp_path):
    events = []
    async with running_blueprint(tmp_path, "readings", SOURCES | ACTIONS) as hass:
        observe(hass, events)
        await update(hass, "2024-01-15T12:00:00Z", "off")
        await update(hass, "2024-01-15T12:00:00Z", "on")
        assert events == ["test_delay"]

    async with running_blueprint(tmp_path, "readings", SOURCES | ACTIONS) as hass:
        observe(hass, events)
        await update(hass, "unavailable", "unavailable")
        await update(hass, "2024-01-15T12:00:00Z", "on")
        await update(hass, "unknown", "unknown")
        await update(hass, "unavailable", "unavailable")
        await update(hass, "2024-01-15T12:00:00Z", "on")
        assert events == ["test_delay"]
        await update(hass, "2024-01-15T12:20:00Z", "off")
        assert events == ["test_delay", "test_reading", "test_recovery"]


async def test_invalid_times_and_clock_changes(tmp_path, caplog):
    """Use absolute instants and let Reading delayed reject ambiguous pump times."""
    events = []
    async with running_blueprint(tmp_path, "readings", SOURCES | ACTIONS) as hass:
        observe(hass, events)
        await update(hass, "2024-03-31T01:55:00+01:00", "off")
        await update(hass, "2024-03-31T03:00:00+02:00", "off")
        await update(hass, "2024-03-31T01:00:00Z", "off")
        assert events == ["test_reading"]
        for invalid in (
            "unknown",
            "unavailable",
            "garbage",
            "2024-04-31T12:05:00Z",
            "2024-05-01T12:05:00",
            "2999-01-15T12:00:00Z",
        ):
            await update(hass, invalid, "off")
        assert events == ["test_reading"]
        assert not [record for record in caplog.records if record.levelno >= 40]

        await update(hass, "2024-10-27T02:55:00+02:00", "off")
        await update(hass, "2024-10-27T02:00:00+01:00", "off")
        await update(hass, "2024-10-27T02:05:00+01:00", "unknown")
        assert events == ["test_reading"] * 3
        await update(hass, "2024-10-27T03:00:00+01:00", "off")
        assert events == ["test_reading"] * 4


async def test_delay_requires_a_fresh_new_reading_to_recover(tmp_path):
    events = []
    async with running_blueprint(tmp_path, "readings", SOURCES | ACTIONS) as hass:
        observe(hass, events)
        await update(hass, "2024-01-15T12:00:00Z", "off")
        await update(hass, "unavailable", "unavailable")
        await update(hass, "2024-01-15T12:00:00Z", "on")
        await update(hass, "2024-01-15T12:00:00Z", "unknown")
        await update(hass, "2024-01-15T12:00:00Z", "off")
        await update(hass, "2024-01-15T12:00:00Z", "on")
        assert events == ["test_delay"]

        await update(hass, "2024-01-15T12:05:00Z", "on")
        await update(hass, "unavailable", "unavailable")
        assert events == ["test_delay", "test_reading"]
        await update(hass, "2024-01-15T12:30:00Z", "off")
        assert events == ["test_delay", "test_reading", "test_reading", "test_recovery"]
        await update(hass, "2024-01-15T12:30:00Z", "on")
        await update(hass, "2024-01-15T12:50:00Z", "off")
        assert events[4:] == ["test_delay", "test_reading", "test_recovery"]


async def test_reload_uses_current_states_as_a_silent_baseline(tmp_path):
    events = []
    async with running_blueprint(tmp_path, "readings", SOURCES | ACTIONS) as hass:
        observe(hass, events)
        await update(hass, "2024-01-15T12:00:00Z", "off")
        await hass.services.async_call("automation", "reload", blocking=True)
        await hass.async_block_till_done()
        assert not events
        await update(hass, "2024-01-15T12:05:00Z", "off")
        assert events == ["test_reading"]

        # A reloaded config entry temporarily leaves restored registry states.
        hass.states.async_set(TIMESTAMP, "unavailable", {"restored": True})
        hass.states.async_set(DELAY, "unavailable", {"restored": True})
        await update(hass, "2024-01-15T12:10:00Z", "on")
        assert events == ["test_reading"]
        await update(hass, "2024-01-15T12:30:00Z", "off")
        assert events == ["test_reading", "test_reading", "test_recovery"]


async def test_editor_inputs_and_no_default_actions(tmp_path):
    from homeassistant.components.automation.helpers import async_get_blueprints

    async with running_blueprint(tmp_path, "readings", SOURCES) as hass:
        blueprint = await async_get_blueprints(hass).async_get_blueprint(
            "carelink/readings.yaml"
        )
        assert blueprint.validate() is None
        for key in SOURCES:
            assert "entity" in blueprint.inputs[key]["selector"]
        for key in ACTIONS:
            assert "action" in blueprint.inputs[key]["selector"]
            assert blueprint.inputs[key]["default"] == []

        calls = []

        @callback
        def capture(event):
            calls.append(event.data["service"])

        hass.bus.async_listen("call_service", capture)
        await update(hass, "2024-01-15T12:00:00Z", "off")
        await update(hass, "2024-01-15T12:00:00Z", "on")
        await update(hass, "2024-01-15T12:20:00Z", "off")
        assert not calls


async def test_action_receives_only_the_kind_of_change(tmp_path):
    """No measurement, patient name or device information in the trigger."""
    payloads = []
    inputs = SOURCES | {
        "on_reading": [
            {"event": "test_trigger", "event_data": {"payload": "{{ trigger }}"}}
        ]
    }
    async with running_blueprint(tmp_path, "readings", inputs) as hass:

        @callback
        def capture(event):
            payloads.append(event.data["payload"])

        hass.bus.async_listen("test_trigger", capture)
        await update(hass, "2024-01-15T12:00:00Z", "off")
        hass.states.async_set(
            TIMESTAMP, "2024-01-15T12:05:00Z", {"friendly_name": "Private"}
        )
        await asyncio.sleep(0)
        await hass.async_block_till_done()
        assert payloads == [
            {
                "id": "0",
                "idx": "0",
                "alias": None,
                "platform": "carelink",
                "change": "reading",
                "description": "CareLink reading",
            }
        ]


def test_reading_trigger_description():
    """The registered trigger must describe all blueprint inputs to HA."""
    path = (
        Path(__file__).resolve().parents[1] / "custom_components/carelink/triggers.yaml"
    )
    fields = load_yaml_dict(str(path))["_"]["fields"]
    for key in ("timestamp", "delay", "type"):
        validate_selector(fields[key]["selector"])
    assert "readings" in fields["type"]["selector"]["select"]["options"]
    assert (
        fields["timestamp"]["selector"]["entity"]["filter"][0]["device_class"]
        == "timestamp"
    )
    assert (
        fields["delay"]["selector"]["entity"]["filter"][0]["device_class"] == "problem"
    )


async def test_old_reload_snapshot_then_new(tmp_path):
    events = []
    async with running_blueprint(tmp_path, "readings", SOURCES | ACTIONS) as hass:
        observe(hass, events)
        await update(hass, "2024-01-15T12:05:00Z", "off")
        await update(hass, "2024-01-15T12:05:00Z", "on")
        assert events == ["test_delay"]
        hass.states.async_set(TIMESTAMP, "unavailable", {"restored": True})
        hass.states.async_set(DELAY, "unavailable", {"restored": True})
        await update(hass, "2024-01-15T12:00:00Z", "on")
        assert events == ["test_delay"]
        await update(hass, "2024-01-15T12:25:00Z", "off")
        assert events == ["test_delay", "test_reading", "test_recovery"]
