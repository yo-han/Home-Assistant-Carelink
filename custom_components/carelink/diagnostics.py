"""Provide a small technical snapshot of one CareLink configuration."""

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import MAJOR_VERSION, MINOR_VERSION
from homeassistant.core import HomeAssistant

from .const import (
    COORDINATOR,
    DOMAIN,
    PEOPLE,
    SCAN_INTERVAL,
    NightscoutStatus,
    RefreshStatus,
)
from .nightscout_uploader import nightscout_needs_confirmation


async def _entry_snapshot(hass: HomeAssistant, entry: ConfigEntry) -> dict:
    """Return only explicit technical fields, including when setup has not completed."""
    runtime = hass.data.get(DOMAIN, {}).get(entry.entry_id, {})
    interval = entry.data.get(SCAN_INTERVAL)
    snapshot = {
        "entry_state": entry.state.value,
        "poll_interval_seconds": interval
        if type(interval) is int and 30 <= interval <= 300
        else None,
    }
    if PEOPLE in entry.data:
        return {
            **snapshot,
            PEOPLE: [
                _outcomes(person, runtime.get(PEOPLE, {}).get(number))
                for number, person in entry.data[PEOPLE].items()
            ],
        }
    return {**snapshot, **_outcomes(entry.data, runtime.get(COORDINATOR))}


def _outcomes(person, coordinator):
    """Report each selection separately, without identifiers or destinations."""
    refresh = RefreshStatus.NOT_RUN
    upload = (
        NightscoutStatus.NOT_RUN
        if person.get("nightscout_url")
        and person.get("nightscout_api")
        and not nightscout_needs_confirmation(person)
        else NightscoutStatus.DISABLED
    )
    if coordinator is not None:
        if isinstance(coordinator.refresh_status, RefreshStatus):
            refresh = coordinator.refresh_status
        if isinstance(coordinator.nightscout_status, NightscoutStatus):
            upload = coordinator.nightscout_status

    return {
        "carelink_refresh": refresh.value,
        "nightscout_upload": upload.value,
    }


# Core #169234 added the administrator check to the download endpoint.
if (MAJOR_VERSION, MINOR_VERSION) >= (2026, 5):
    async_get_config_entry_diagnostics = _entry_snapshot
