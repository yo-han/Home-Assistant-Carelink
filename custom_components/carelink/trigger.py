"""Automation trigger for the optional CareLink readings blueprint."""

from asyncio import Handle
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
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.trigger import TriggerActionType, TriggerInfo
from homeassistant.helpers.typing import ConfigType
from homeassistant.util import dt as dt_util

from .const import DOMAIN

TRIGGER_SCHEMA = cv.TRIGGER_BASE_SCHEMA.extend(
    {
        vol.Required(CONF_PLATFORM): DOMAIN,
        vol.Required(CONF_TYPE): "readings",
        vol.Required("timestamp"): cv.entity_domain("sensor"),
        vol.Required("delay"): cv.entity_domain("binary_sensor"),
    }
)


async def async_attach_trigger(
    hass: HomeAssistant,
    config: ConfigType,
    action: TriggerActionType,
    trigger_info: TriggerInfo,
) -> CALLBACK_TYPE:
    """Track the newest measurement and the interruption only while attached."""
    timestamp_id = config["timestamp"]
    delay_id = config["delay"]
    job = HassJob(action)
    latest: datetime | None = None
    delayed = False
    snapshot = True
    pending: Handle | None = None

    @callback
    def fire(change: str, context: Context) -> None:
        # Keep source states, names and measurements out of trigger payloads.
        trigger = {
            **trigger_info["trigger_data"],
            "platform": DOMAIN,
            "change": change,
            "description": f"CareLink {change}",
        }
        hass.async_run_hass_job(job, {"trigger": trigger}, context)

    @callback
    def evaluate(context: Context | None = None) -> None:
        nonlocal latest, delayed, snapshot, pending
        pending = None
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
