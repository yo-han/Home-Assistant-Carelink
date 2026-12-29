"""Medtronic CareLink integration."""

from __future__ import annotations

import hashlib
import inspect
import logging
from asyncio import CancelledError
from collections.abc import Mapping
from datetime import timedelta
from pathlib import Path
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers import update_coordinator
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import (
    AUTH_FILE_PREFIX,
    CarelinkAuthRejected,
    CarelinkClient,
    CarelinkLinkUnavailable,
    CarelinkSelectionRequired,
    CarelinkUnavailable,
    redacted_exception,
    save_login_data,
)
from .const import (
    CLIENT,
    COORDINATOR,
    DOMAIN,
    SCAN_INTERVAL,
    UPLOADER,
    NightscoutStatus,
    RefreshStatus,
)
from .entity import async_migrate_entity_ids
from .nightscout_uploader import NightscoutUploader, nightscout_needs_confirmation
from .parser import parse_data, resolve_timezone, update_temp_target

_HAS_RETRY_AFTER = "retry_after" in inspect.signature(UpdateFailed).parameters
_UNREACHABLE = getattr(update_coordinator, "UpdateFailedUnreachable", UpdateFailed)

PLATFORMS = [Platform.SENSOR, Platform.BINARY_SENSOR]

_LOGGER = logging.getLogger(__name__)


def create_client(
    config: Mapping[str, Any], config_path: str, entry_id: str | None = None
) -> CarelinkClient:
    """Use the same credentials and patient selection during validation and setup."""
    client = CarelinkClient(
        config.get("cl_refresh_token"),
        config.get("cl_token"),
        config.get("cl_client_id"),
        config.get("cl_client_secret"),
        config.get("cl_mag_identifier"),
        config.get("patientId"),
        config_path=config_path,
        entry_id=entry_id,
        selected_key=config.get("patient_key"),
    )
    client.login_source = config.get("login_source")
    if "login_data" in config:
        client.use_login_data(config["login_data"])
    return client


async def close_client(client: CarelinkClient | NightscoutUploader, name: str) -> None:
    """Keep cleanup failures private and allow remaining clients to close."""
    try:
        await client.close()
    except Exception as error:
        _LOGGER.warning("Failed to close %s", name, exc_info=redacted_exception(error))


def repair_id(kind: str, entry_id: str) -> str:
    """Keep local entry IDs out of the Repairs included in diagnostics."""
    return f"{kind}_{hashlib.sha256(entry_id.encode()).hexdigest()}"


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up CareLink from a config entry."""
    config_path = hass.config.path()
    if "login_data" in entry.data:
        # Only a successfully completed setup has an entry ID. Hand the candidate
        # to the same private file used by token refresh, then drop the extra copy.
        data = dict(entry.data)
        credentials = data.pop("login_data")
        target = Path(config_path) / f"{AUTH_FILE_PREFIX}_{entry.entry_id}.json"
        try:
            await hass.async_add_executor_job(save_login_data, target, credentials)
        except OSError:
            raise ConfigEntryNotReady("Could not save CareLink login data") from None
        hass.config_entries.async_update_entry(entry, data=data)

    config = entry.data
    entry_data: dict[str, Any] = {
        CLIENT: create_client(config, config_path, entry.entry_id)
    }
    issue = repair_id("nightscout", entry.entry_id)
    paused = nightscout_needs_confirmation(config)
    if paused:
        ir.async_create_issue(
            hass,
            DOMAIN,
            issue,
            is_fixable=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="confirm_nightscout",
        )
    else:
        ir.async_delete_issue(hass, DOMAIN, issue)
    if not paused and config.get("nightscout_url") and config.get("nightscout_api"):
        entry_data[UPLOADER] = NightscoutUploader(
            config["nightscout_url"],
            config["nightscout_api"],
            config_path=config_path,
            entry_id=entry.entry_id,
        )
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = entry_data

    try:
        coordinator = CarelinkCoordinator(
            hass, entry, update_interval=timedelta(seconds=config[SCAN_INTERVAL])
        )
        await coordinator.async_config_entry_first_refresh()
        async_migrate_entity_ids(coordinator)
    except (Exception, CancelledError):
        await _remove_entry(hass, entry)
        raise
    entry_data[COORDINATOR] = coordinator
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove only this entry's private files, never user-supplied sources."""
    ir.async_delete_issue(hass, DOMAIN, repair_id("link", entry.entry_id))
    ir.async_delete_issue(hass, DOMAIN, repair_id("nightscout", entry.entry_id))

    def remove_files() -> None:
        for name in (
            f"{AUTH_FILE_PREFIX}_{entry.entry_id}.json",
            f"carelink_ns_dedup_{entry.entry_id}.json",
            f"carelink_ns_dedup_{entry.entry_id}.json.tmp",
        ):
            Path(hass.config.path(name)).unlink(missing_ok=True)

    await hass.async_add_executor_job(remove_files)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Close the clients only once both platforms have unloaded."""
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False

    await _remove_entry(hass, entry)
    return True


async def _remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Release both connections on unload or a failed initial refresh."""
    entry_data = hass.data[DOMAIN].pop(entry.entry_id)
    if CLIENT in entry_data:
        await close_client(entry_data[CLIENT], "CareLink client")
    if UPLOADER in entry_data:
        await close_client(entry_data[UPLOADER], "Nightscout uploader")


class CarelinkCoordinator(DataUpdateCoordinator):
    """Poll CareLink once per update for both platforms and Nightscout."""

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, update_interval: timedelta
    ):
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=update_interval,
        )
        entry_data = hass.data[DOMAIN][entry.entry_id]
        self.client = entry_data[CLIENT]
        self.uploader = entry_data.get(UPLOADER)
        self.nightscout_status = (
            NightscoutStatus.NOT_RUN if self.uploader else NightscoutStatus.DISABLED
        )

    @property
    def refresh_status(self) -> RefreshStatus:
        """HA starts with last_update_success set, even before the first poll."""
        if not self.last_update_success:
            return RefreshStatus.FAILURE
        if self.data is None:
            return RefreshStatus.NOT_RUN
        return RefreshStatus.SUCCESS

    async def _async_update_data(self) -> dict:
        issue_id = repair_id("link", self.config_entry.entry_id)
        try:
            if not await self.client.login():
                raise UpdateFailed("Could not sign in to CareLink")
            response = await self.client.get_recent_data()
            if response is None:
                raise UpdateFailed("No data received from CareLink")
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            recent_data = response.get("patientData", response) or {}
            timezone = resolve_timezone(recent_data)
            data = parse_data(recent_data, timezone)
            if self.uploader:
                try:
                    self.nightscout_status = await self.uploader.send_recent_data(
                        recent_data, timezone
                    )
                except Exception as error:
                    self.nightscout_status = NightscoutStatus.FAILURE
                    _LOGGER.warning(
                        "Nightscout upload failed", exc_info=redacted_exception(error)
                    )

                # Uploads can cross a minute boundary or outlast the target.
                update_temp_target(data, recent_data)

            _LOGGER.debug("Parsed %d CareLink fields", len(data))
            return data
        except (CarelinkSelectionRequired, CarelinkLinkUnavailable) as error:
            confirm = isinstance(error, CarelinkSelectionRequired)
            ir.async_create_issue(
                self.hass,
                DOMAIN,
                issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.ERROR,
                translation_key="confirm_link" if confirm else "link_unavailable",
            )
            reason = (
                "Reconfigure CareLink to confirm the person to follow"
                if confirm
                else "Restore the selected link in CareLink to resume updates"
            )
            raise UpdateFailed(reason) from None
        except CarelinkAuthRejected:
            raise ConfigEntryAuthFailed("CareLink rejected the saved login") from None
        except CarelinkUnavailable as error:
            if error.unreachable:
                raise _UNREACHABLE("Could not reach CareLink") from None
            if _HAS_RETRY_AFTER and error.retry_after is not None:
                raise UpdateFailed(
                    "CareLink is unavailable", retry_after=error.retry_after
                ) from None
            raise UpdateFailed("CareLink is unavailable") from None
        except (
            ValueError,
            TypeError,
            KeyError,
            AttributeError,
            OverflowError,
        ) as error:
            # Home Assistant includes the exception chain in debug logs.
            error_type = type(error).__name__

        raise UpdateFailed(f"Invalid CareLink response ({error_type})")
