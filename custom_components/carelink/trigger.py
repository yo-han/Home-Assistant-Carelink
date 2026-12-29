"""Automation trigger for the optional CareLink blueprints."""

from asyncio import Handle
from collections.abc import Callable
from datetime import datetime

import voluptuous as vol
from homeassistant.const import (
    ATTR_RESTORED,
    CONF_PLATFORM,
    CONF_TYPE,
    STATE_OFF,
    STATE_ON,
)
from homeassistant.core import (
    CALLBACK_TYPE,
    Context,
    Event,
    EventStateChangedData,
    HassJob,
    HomeAssistant,
    callback,
)
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.dispatcher import async_dispatcher_connect
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.trigger import TriggerActionType, TriggerInfo
from homeassistant.helpers.typing import ConfigType
from homeassistant.util import dt as dt_util

from .const import ALERT_SIGNAL, DOMAIN

READINGS_SCHEMA = cv.TRIGGER_BASE_SCHEMA.extend(
    {
        vol.Required(CONF_PLATFORM): DOMAIN,
        vol.Required(CONF_TYPE): "readings",
        vol.Required("timestamp"): cv.entity_domain("sensor"),
        vol.Required("delay"): cv.entity_domain("binary_sensor"),
    }
)
ALERTS_SCHEMA = cv.TRIGGER_BASE_SCHEMA.extend(
    {
        vol.Required(CONF_PLATFORM): DOMAIN,
        vol.Required(CONF_TYPE): "alerts",
        vol.Required("connection"): cv.entity_domain("binary_sensor"),
        vol.Required("suspension"): cv.entity_domain("binary_sensor"),
        vol.Required("notification"): cv.entity_domain("sensor"),
    }
)
TRIGGER_SCHEMA = vol.Any(READINGS_SCHEMA, ALERTS_SCHEMA)


async def async_attach_trigger(
    hass: HomeAssistant,
    config: ConfigType,
    action: TriggerActionType,
    trigger_info: TriggerInfo,
) -> CALLBACK_TYPE:
    """Listen only while the user has the automation enabled."""
    job = HassJob(action)

    @callback
    def fire(change: str, context: Context | None) -> None:
        # Only pass the change, never the source states or alarm attributes.
        trigger = {
            **trigger_info["trigger_data"],
            "platform": DOMAIN,
            "change": change,
            "description": f"CareLink {change}",
        }
        hass.async_run_hass_job(job, {"trigger": trigger}, context)

    if config[CONF_TYPE] == "readings":
        return _attach_readings(hass, config, fire)
    return _attach_alerts(hass, config, fire)


def _same_device(registry: er.EntityRegistry, first: str, *others: str) -> bool:
    """Resolve at event time because devices may still be loading at startup."""
    source = registry.async_get(first)
    if not source or not source.device_id or source.platform != DOMAIN:
        return False
    for entity_id in others:
        entity = registry.async_get(entity_id)
        if (
            not entity
            or entity.platform != DOMAIN
            or entity.device_id != source.device_id
            or entity.config_entry_id != source.config_entry_id
        ):
            return False
    return True


def _attach_alerts(
    hass: HomeAssistant,
    config: ConfigType,
    fire: Callable[[str, Context | None], None],
) -> CALLBACK_TYPE:
    """Route confirmed changes from the selected device."""
    connection = config["connection"]
    suspension = config["suspension"]
    notification = config["notification"]
    registry = er.async_get(hass)

    @callback
    def fire_if_same_device(change: str, context: Context | None = None) -> None:
        if _same_device(registry, connection, suspension, notification):
            fire(change, context)

    @callback
    def connection_changed(connected: bool) -> None:
        fire_if_same_device("restored" if connected else "lost")

    @callback
    def suspension_changed(suspended: bool) -> None:
        fire_if_same_device("suspended" if suspended else "resumed")

    @callback
    def notify() -> None:
        fire_if_same_device("notification")

    subscriptions = [
        async_dispatcher_connect(hass, ALERT_SIGNAL.format(kind, config[kind]), handler)
        for kind, handler in (
            ("connection", connection_changed),
            ("suspension", suspension_changed),
            ("notification", notify),
        )
    ]

    @callback
    def detach() -> None:
        for unsubscribe in subscriptions:
            unsubscribe()

    return detach


def _attach_readings(
    hass: HomeAssistant,
    config: ConfigType,
    fire: Callable[[str, Context | None], None],
) -> CALLBACK_TYPE:
    """Track the newest measurement and the interruption only while attached."""
    timestamp_id = config["timestamp"]
    delay_id = config["delay"]
    registry = er.async_get(hass)
    latest: datetime | None = None
    delayed = False
    snapshot = True
    pending: Handle | None = None

    @callback
    def evaluate(context: Context | None = None) -> None:
        nonlocal latest, delayed, snapshot, pending
        pending = None
        if not _same_device(registry, timestamp_id, delay_id):
            return
        timestamp = hass.states.get(timestamp_id)
        delay = hass.states.get(delay_id)
        if (
            timestamp is None
            or delay is None
            or timestamp.attributes.get(ATTR_RESTORED)
            or delay.attributes.get(ATTR_RESTORED)
            or delay.state not in (STATE_ON, STATE_OFF)
        ):
            return
        try:
            reading = datetime.fromisoformat(timestamp.state)
        except ValueError:
            return  # Includes unknown and unavailable.
        if reading.tzinfo is None or reading > dt_util.utcnow():
            return
        if latest is not None and reading < latest:
            # An older first poll completes a reload without moving the baseline
            # backwards or forgetting an interruption that is still in progress.
            snapshot = False
            return

        newer = latest is None or reading > latest
        latest = reading
        if snapshot or context is None:
            delayed = delay.state == STATE_ON
            snapshot = False
            return

        if newer:
            fire("reading", context)
        if not delayed and delay.state == STATE_ON:
            delayed = True
            fire("delay", context)
        elif delayed and newer and delay.state == STATE_OFF:
            delayed = False
            fire("recovery", context)

    @callback
    def changed(event: Event[EventStateChangedData]) -> None:
        nonlocal pending, snapshot
        state = event.data["new_state"]
        if state is None or state.attributes.get(ATTR_RESTORED):
            snapshot = True
        # The coordinator writes both states in the same event loop turn.
        # Read them together so a poll never uses the previous delay status.
        if pending is None:
            pending = hass.loop.call_soon(evaluate, event.context)

    evaluate()
    unsubscribe = async_track_state_change_event(
        hass, (timestamp_id, delay_id), changed
    )

    @callback
    def detach() -> None:
        unsubscribe()
        if pending is not None:
            pending.cancel()

    return detach
