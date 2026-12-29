"""Provide a small technical snapshot of one CareLink configuration."""

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import MAJOR_VERSION, MINOR_VERSION
from homeassistant.core import HomeAssistant

from .const import (
    COORDINATOR,
    DOMAIN,
    SCAN_INTERVAL,
    NightscoutStatus,
    RefreshStatus,
)
from .nightscout_uploader import nightscout_needs_confirmation


async def _entry_snapshot(hass: HomeAssistant, entry: ConfigEntry) -> dict:
    """Return only explicit technical fields, including when setup has not completed."""
    coordinator = hass.data.get(DOMAIN, {}).get(entry.entry_id, {}).get(COORDINATOR)
    interval = entry.data.get(SCAN_INTERVAL)
    refresh = RefreshStatus.NOT_RUN
    upload = (
        NightscoutStatus.NOT_RUN
        if entry.data.get("nightscout_url")
        and entry.data.get("nightscout_api")
        and not nightscout_needs_confirmation(entry.data)
        else NightscoutStatus.DISABLED
    )
    if coordinator is not None:
        if isinstance(coordinator.refresh_status, RefreshStatus):
            refresh = coordinator.refresh_status
        if isinstance(coordinator.nightscout_status, NightscoutStatus):
            upload = coordinator.nightscout_status

    return {
        "entry_state": entry.state.value,
        "poll_interval_seconds": interval
        if type(interval) is int and 30 <= interval <= 300
        else None,
        "carelink_refresh": refresh.value,
        "nightscout_upload": upload.value,
    }


# Core #169234 added the administrator check to the download endpoint.
if (MAJOR_VERSION, MINOR_VERSION) >= (2026, 5):
    async_get_config_entry_diagnostics = _entry_snapshot
