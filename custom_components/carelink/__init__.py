"""Medtronic CareLink integration."""

from __future__ import annotations

import hashlib
import inspect
import logging
import math
from asyncio import CancelledError, Lock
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
from .capabilities import FeatureTracker
from .const import (
    CLIENT,
    COORDINATOR,
    DEVICE_PUMP_MODEL,
    DEVICE_PUMP_NAME,
    DOMAIN,
    PEOPLE,
    SCAN_INTERVAL,
    UPLOADER,
    NightscoutStatus,
    RefreshStatus,
)
from .entity import async_migrate_entity_ids, async_update_device_model
from .nightscout_uploader import NightscoutUploader, nightscout_needs_confirmation
from .parser import parse_data, resolve_timezone, update_temp_target
from .people import person_scope, redirect_check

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


def _create_uploader(
    hass: HomeAssistant, person: Mapping[str, Any], scope: str, entry: ConfigEntry
) -> NightscoutUploader | None:
    """Check only the destination confirmed for this selection."""
    issue = repair_id("nightscout", scope)
    paused = nightscout_needs_confirmation(person)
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
    if not paused and person.get("nightscout_url") and person.get("nightscout_api"):
        return NightscoutUploader(
            person["nightscout_url"],
            person["nightscout_api"],
            config_path=hass.config.path(),
            entry_id=scope,
            redirect_allowed=redirect_check(entry),
        )
    return None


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
        CLIENT: create_client(config, config_path, entry.entry_id),
        PEOPLE: {},
        "session_lock": Lock(),
        UPLOADER: {},
    }
    hass.data.setdefault(DOMAIN, {})[entry.entry_id] = entry_data

    try:
        # Keep the original one-person format until a second link is added.
        selections = config.get(PEOPLE, {"1": config})
        for number, person in selections.items():
            scope = person_scope(entry.entry_id, number)
            uploader = _create_uploader(hass, person, scope, entry)
            if uploader:
                entry_data[UPLOADER][number] = uploader
            coordinator = CarelinkCoordinator(
                hass,
                entry,
                update_interval=timedelta(seconds=config[SCAN_INTERVAL]),
                number=number,
            )
            entry_data[PEOPLE][number] = coordinator
            try:
                await coordinator.async_config_entry_first_refresh()
            except ConfigEntryNotReady as error:
                if PEOPLE not in config:
                    raise
                # The entry stays loaded, so HA won't schedule its setup retry.
                # Apply the hint only to this person's first scheduled update.
                if delay := getattr(error, "retry_after", None):
                    coordinator.update_interval = timedelta(seconds=delay)
                # A missing person must not keep the other devices offline.
                # HA retries this coordinator through its own entity listeners.
                coordinator.data = parse_data({}, resolve_timezone({}))
                coordinator.data[DEVICE_PUMP_NAME] = f"CareLink {number}"
            async_migrate_entity_ids(coordinator)
    except (Exception, CancelledError):
        await _remove_entry(hass, entry)
        raise
    if PEOPLE not in config:
        entry_data[COORDINATOR] = entry_data[PEOPLE]["1"]
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


def coordinators(hass: HomeAssistant, entry: ConfigEntry):
    """Return one independent coordinator per selected person."""
    runtime = hass.data[DOMAIN][entry.entry_id]
    if PEOPLE in runtime:
        return runtime[PEOPLE].values()
    return [runtime[COORDINATOR]]


async def async_remove_uploads(hass: HomeAssistant, scope: str) -> None:
    """Remove only the selected person's upload tracking and link warning."""
    ir.async_delete_issue(hass, DOMAIN, repair_id("link", scope))
    ir.async_delete_issue(hass, DOMAIN, repair_id("nightscout", scope))

    def remove_files() -> None:
        for suffix in (".json", ".json.tmp"):
            Path(hass.config.path(f"carelink_ns_dedup_{scope}{suffix}")).unlink(
                missing_ok=True
            )

    await hass.async_add_executor_job(remove_files)


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove only this entry's private files, never user-supplied sources."""
    for number in entry.data.get(PEOPLE, {"1": entry.data}):
        await async_remove_uploads(hass, person_scope(entry.entry_id, number))
    target = Path(hass.config.path(f"{AUTH_FILE_PREFIX}_{entry.entry_id}.json"))
    await hass.async_add_executor_job(target.unlink, True)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Close the clients only once both platforms have unloaded."""
    if not await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        return False

    await _remove_entry(hass, entry)
    return True


async def _remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Drain pending requests before closing connections and removing files."""
    runtime = hass.data[DOMAIN].pop(entry.entry_id)
    for coordinator in runtime[PEOPLE].values():
        await coordinator.async_stop_polling()
    async with runtime["session_lock"]:
        await close_client(runtime[CLIENT], "CareLink client")
    for uploader in runtime[UPLOADER].values():
        await close_client(uploader, "Nightscout uploader")


class CarelinkCoordinator(DataUpdateCoordinator):
    """Poll CareLink once per update for both platforms and Nightscout."""

    def __init__(
        self,
        hass: HomeAssistant,
        entry: ConfigEntry,
        update_interval: timedelta,
        *,
        number: str = "1",
    ):
        super().__init__(
            hass,
            _LOGGER,
            config_entry=entry,
            name=DOMAIN,
            update_interval=update_interval,
        )
        entry_data = hass.data[DOMAIN][entry.entry_id]
        self.account = entry_data
        self.features = FeatureTracker()
        self.client = entry_data[CLIENT]
        self.number = number
        self.device_identifiers = None
        self.scope = person_scope(entry.entry_id, number)
        self.selected_key = (
            entry.data[PEOPLE][number]["patient_key"] if PEOPLE in entry.data else None
        )
        self.session_lock = entry_data.setdefault("session_lock", Lock())
        self.poll_lock = Lock()
        self.configured_interval = update_interval
        self.stopped = False
        self.uploader = entry_data.get(UPLOADER, {}).get(number)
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

    async def async_stop_polling(self) -> None:
        """Wait for a running upload before removing its deduplication file."""
        self.stopped = True
        async with self.poll_lock:
            await self.async_shutdown()

    async def _async_update_data(self) -> dict:
        async with self.poll_lock:
            if self.stopped:
                raise UpdateFailed("CareLink polling stopped")
            self.update_interval = self.configured_interval
            data = await self._poll()
            async_update_device_model(self, data[DEVICE_PUMP_MODEL])
            return data

    async def _login(self) -> bool:
        """Share a login delay across people, keeping display failures independent."""
        if self.selected_key is None:
            return await self.client.login()
        if deadline := self.account.get("login_after"):
            remaining = math.ceil(deadline - self.hass.loop.time())
            if remaining > 0:
                raise CarelinkUnavailable(retry_after=remaining)
            del self.account["login_after"]
        try:
            return await self.client.login()
        except CarelinkUnavailable as error:
            if error.retry_after is not None:
                self.account["login_after"] = self.hass.loop.time() + error.retry_after
            raise

    async def _poll(self) -> dict:
        issue_id = repair_id("link", self.scope)
        try:
            # One session can rotate its token. Keep the link check and request
            # together, but let other people poll while Nightscout is uploading.
            async with self.session_lock:
                if self.account.get("auth_failed"):
                    raise CarelinkAuthRejected
                if not await self._login():
                    raise UpdateFailed("Could not sign in to CareLink")
                if self.selected_key is None:
                    response = await self.client.get_recent_data()
                else:
                    response = await self.client.get_recent_data(
                        selected_key=self.selected_key
                    )
            if response is None:
                raise UpdateFailed("No data received from CareLink")
            ir.async_delete_issue(self.hass, DOMAIN, issue_id)
            recent_data = response.get("patientData", response) or {}
            timezone = resolve_timezone(recent_data)
            data = parse_data(recent_data, timezone)
            if self.number != "1":
                data[DEVICE_PUMP_NAME] = f"CareLink {self.number}"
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

            self.features.observe(data, recent_data)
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
            self.account["auth_failed"] = True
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
