"""Guide the user through CareLink sign-in, polling and optional uploads."""

from __future__ import annotations

import logging
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import voluptuous as vol
from homeassistant import config_entries
from homeassistant.components.file_upload import process_uploaded_file
from homeassistant.core import HomeAssistant, callback
from homeassistant.data_entry_flow import FlowResult
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.selector import (
    FileSelector,
    FileSelectorConfig,
    SelectSelector,
    SelectSelectorConfig,
    SelectSelectorMode,
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from . import async_remove_uploads, close_client, create_client
from .api import (
    LEGACY_AUTH_FILE,
    SHARED_AUTH_FILE,
    CarelinkAuthRejected,
    CarelinkLinkUnavailable,
    CarelinkUnavailable,
    login_fields,
    read_login_file,
    redacted_exception,
)
from .const import (
    CLIENT,
    DEFAULT_READING_DELAY_MINUTES,
    DOMAIN,
    PEOPLE,
    READING_DELAY_MINUTES,
    SCAN_INTERVAL,
)
from .entity import async_remove_person
from .nightscout_uploader import NightscoutUploader, nightscout_needs_confirmation
from .people import (
    PERSON_FIELDS,
    person_scope,
    redirect_check,
    selected_people,
    updated_settings,
)

_LOGGER = logging.getLogger(__name__)

_PASSWORD = TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))
_MANUAL_KEYS = {
    "cl_token": "access_token",
    "cl_refresh_token": "refresh_token",
    "cl_client_id": "client_id",
    "cl_client_secret": "client_secret",
    "cl_mag_identifier": "mag-identifier",
}


def _read_login_data(hass: HomeAssistant, source: str, values: dict) -> dict[str, str]:
    """Read exactly the selected source. HA owns the temporary upload."""
    if source == "manual":
        return login_fields(
            {
                key: values[field]
                for field, key in _MANUAL_KEYS.items()
                if field in values
            }
        )
    if source == "upload":
        with process_uploaded_file(hass, values["file"]) as path:
            return read_login_file(path, limit=True)
    filename = LEGACY_AUTH_FILE if values.get("use_legacy_file") else SHARED_AUTH_FILE
    return read_login_file(hass.config.path(filename))


def _selector(choices: dict[str, str]) -> SelectSelector:
    return SelectSelector(
        SelectSelectorConfig(
            options=[{"value": key, "label": label} for key, label in choices.items()],
            mode=SelectSelectorMode.LIST,
        )
    )


def _settings_schema(defaults: dict) -> vol.Schema:
    """Only non-sensitive values can become form defaults."""
    return vol.Schema(
        {
            vol.Required(
                SCAN_INTERVAL, default=defaults.get(SCAN_INTERVAL, 60)
            ): vol.All(vol.Coerce(str), vol.Coerce(int), vol.Range(min=30, max=300)),
            vol.Required(
                READING_DELAY_MINUTES,
                default=defaults.get(
                    READING_DELAY_MINUTES, DEFAULT_READING_DELAY_MINUTES
                ),
            ): vol.All(vol.Coerce(str), vol.Coerce(int), vol.Range(min=1, max=1440)),
            vol.Required(
                "enable_nightscout",
                default=bool(
                    defaults.get("nightscout_url") and defaults.get("nightscout_api")
                ),
            ): bool,
        }
    )


async def validate_input(
    hass: HomeAssistant, data: dict[str, Any], entry_id: str | None = None
) -> dict[str, str]:
    """Validate a candidate in isolation. Never rotate a running client's tokens."""
    replacement = entry_id is not None and "login_data" in data
    if (
        not replacement
        and entry_id is not None
        and entry_id in hass.data.get(DOMAIN, {})
    ):
        return {}
    client = create_client(data, hass.config.path(), entry_id)
    try:
        if replacement:
            if not await client.matches_saved_account():
                raise WrongAccount
            if not await client.login(renew=True):
                raise InvalidAuth
        elif not await client.login():
            raise InvalidAuth
        if "login_data" in data:
            # The provider may have rotated an expired token during validation.
            data["login_data"] = client.login_data
        return client.pending_links
    finally:
        await close_client(client, "CareLink client during validation")


async def validate_nightscout(
    url: str, secret: str, *, redirect_allowed: Callable[[], bool] | None = None
) -> str | None:
    """Validate both submitted values before contacting the chosen server."""
    try:
        parsed = httpx.URL(url)
    except httpx.InvalidURL:
        return "invalid_nightscout"
    if (
        not secret.strip()
        or parsed.scheme not in ("http", "https")
        or not parsed.host
        or parsed.userinfo
        or (parsed.port is not None and not 1 <= parsed.port <= 65535)
        or any(c.isspace() or c in "\\?#" for c in url)
    ):
        return "invalid_nightscout"
    uploader = NightscoutUploader(url, secret, redirect_allowed=redirect_allowed)
    try:
        if await uploader.reachServer():
            return None
    except (httpx.HTTPError, TimeoutError, OSError):
        return "nightscout_unreachable"
    except Exception as error:
        _LOGGER.error(
            "Nightscout validation failed", exc_info=redacted_exception(error)
        )
        return "unknown"
    finally:
        await close_client(uploader, "Nightscout uploader during validation")
    return "nightscout_unreachable"


class ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Keep candidate credentials private to this flow until the final submission."""

    VERSION = 1

    def __init__(self) -> None:
        super().__init__()
        self._pending: dict[str, Any] = {}
        self._choices: dict[str, str] = {}
        self._entry: config_entries.ConfigEntry | None = None
        self._reauth_data = None
        self._original = None
        self._number: str | None = None

    @callback
    def async_remove(self) -> None:
        """Release candidate data on cancellation or completion."""
        self._pending = {}
        self._choices = {}
        self._reauth_data = None
        self._original = None
        super().async_remove()

    async def _validate(
        self, data: dict[str, Any], entry_id: str | None = None
    ) -> dict[str, str]:
        try:
            self._choices = await validate_input(self.hass, data, entry_id)
        except CarelinkLinkUnavailable:
            if data.get("patientId") or "patient_key" in data:
                return {"base": "link_unavailable"}
            return {"base": "no_active_links"}
        except (CarelinkUnavailable, httpx.HTTPError, TimeoutError):
            return {"base": "cannot_connect"}
        except WrongAccount:
            return {"base": "wrong_account"}
        except (InvalidAuth, CarelinkAuthRejected):
            return {"base": "invalid_auth"}
        except Exception as error:
            _LOGGER.error(
                "Unexpected configuration error", exc_info=redacted_exception(error)
            )
            return {"base": "unknown"}
        return {}

    async def async_step_user(self, user_input=None) -> FlowResult:
        """Select a login method before asking for credentials."""
        return self.async_show_menu(
            step_id="user", menu_options=["shared", "upload", "manual"]
        )

    async def async_step_reauth(self, entry_data) -> FlowResult:
        """Use the entry HA linked to this repair. Never prefill its credentials."""
        self._entry = self._get_reauth_entry()
        self._reauth_data = self._entry.data
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input=None) -> FlowResult:
        """Ask for new credentials without changing polling or upload settings."""
        return self.async_show_menu(
            step_id="reauth_confirm", menu_options=["shared", "upload", "manual"]
        )

    async def _finish_reauth(self, candidate: dict) -> FlowResult:
        """Hand off verified credentials through the normal atomic setup path."""
        # The user can cancel or another flow can change the entry during login.
        if self._entry.data is not self._reauth_data:
            self._choices = {}
            self._pending = {}
            return self.async_abort(reason="selection_changed")
        if self._choices:
            # Legacy entries need confirmation even for a single link.
            self._pending = candidate
            return await self.async_step_person()
        self._reauth_data = None
        data = {k: v for k, v in self._entry.data.items() if k not in _MANUAL_KEYS}
        return self.async_update_reload_and_abort(
            self._entry, data={**data, **candidate}
        )

    async def async_step_shared(self, user_input=None) -> FlowResult:
        """Check the Token Generator file, including on each retry."""
        return await self._source_step("shared", {}, user_input)

    async def async_step_upload(self, user_input=None) -> FlowResult:
        """Import an upload via Home Assistant's file selector."""
        return await self._source_step(
            "upload",
            {
                vol.Required("file"): FileSelector(
                    FileSelectorConfig(accept=".json,application/json")
                )
            },
            user_input,
        )

    async def async_step_manual(self, user_input=None) -> FlowResult:
        """Support both Auth0 and MAG login fields."""
        return await self._source_step(
            "manual",
            {
                vol.Required("cl_token"): _PASSWORD,
                vol.Required("cl_refresh_token"): _PASSWORD,
                vol.Required("cl_client_id"): _PASSWORD,
                vol.Optional("cl_client_secret"): _PASSWORD,
                vol.Optional("cl_mag_identifier"): _PASSWORD,
            },
            user_input,
        )

    async def _source_step(
        self, source: str, fields: dict, user_input: dict | None
    ) -> FlowResult:
        errors = {}
        if user_input is not None:
            try:
                credentials = await self.hass.async_add_executor_job(
                    _read_login_data, self.hass, source, user_input
                )
            except FileNotFoundError:
                errors["base"] = (
                    "missing_file" if source == "shared" else "invalid_file"
                )
            except (OSError, TypeError, ValueError, RecursionError, KeyError):
                errors["base"] = (
                    "invalid_auth" if source == "manual" else "invalid_file"
                )
            else:
                data = {"login_source": source, "login_data": credentials}
                entry = self._entry
                if entry:
                    for key in ("patientId", "patient_key"):
                        if key in entry.data:
                            data[key] = entry.data[key]
                errors = await self._validate(data, entry.entry_id if entry else None)
                if not errors and entry and PEOPLE in entry.data:
                    # An unrelated list or a direct patient account cannot take
                    # over. A missing link need not block the rest of the family.
                    keys = {p["patient_key"] for p in entry.data[PEOPLE].values()}
                    if keys.isdisjoint(self._choices):
                        errors = {"base": "link_unavailable"}
                    self._choices = {}
                if not errors:
                    if entry:
                        return await self._finish_reauth(data)
                    self._pending = data
                    if len(self._choices) > 1:
                        return await self.async_step_person()
                    if self._choices:
                        self._pending["patient_key"] = next(iter(self._choices))
                        self._choices = {}
                    return await self.async_step_settings()
        if source == "shared" and await self.hass.async_add_executor_job(
            Path(self.hass.config.path(LEGACY_AUTH_FILE)).is_file
        ):
            fields[vol.Optional("use_legacy_file", default=False)] = bool
        return self.async_show_form(
            step_id=source,
            data_schema=vol.Schema(fields),
            errors=errors,
        )

    async def async_step_person(self, user_input=None) -> FlowResult:
        """Check the selected link again before continuing with this entry."""
        errors = {}
        if user_input is not None:
            key = user_input.get("patient_key")
            if key not in self._choices:
                errors = {"base": "link_unavailable"}
            else:
                entry = self._entry
                reauth = self.context.get("source") == config_entries.SOURCE_REAUTH
                candidate = {
                    **(entry.data if entry and not reauth else self._pending),
                    "patient_key": key,
                }
                errors = await self._validate(
                    candidate, entry.entry_id if entry and not reauth else None
                )
                if not errors:
                    if reauth:
                        return await self._finish_reauth(candidate)
                    if entry:
                        self._pending["patient_key"] = key
                        return await self.async_step_reconfigure()
                    self._pending = candidate
                    return await self.async_step_settings()
        return self.async_show_form(
            step_id="person",
            data_schema=vol.Schema(
                {vol.Required("patient_key"): _selector(self._choices)}
            ),
            errors=errors,
        )

    async def async_step_settings(self, user_input=None) -> FlowResult:
        """Configure polling and opt in to Nightscout."""
        if user_input is not None:
            return await self._apply_settings(user_input)
        return self.async_show_form(
            step_id="settings", data_schema=_settings_schema({})
        )

    async def async_step_reconfigure(self, user_input=None) -> FlowResult:
        """Keep account and person settings together on all supported HA versions."""
        if self._entry is None:
            self._entry = self.hass.config_entries.async_get_entry(
                self.context["entry_id"]
            )
            self._original = self._entry.data
            if user_input is None and selected_people(self._original):
                # Older direct accounts could save their own username here.
                runtime = self.hass.data.get(DOMAIN, {}).get(self._entry.entry_id)
                if not runtime or not runtime[CLIENT].is_direct_account:
                    return await self.async_step_manage()

        defaults = self._entry.data
        errors = {}
        if PEOPLE in defaults:
            if self._number not in defaults[PEOPLE]:
                return self.async_abort(reason="selection_changed")
            defaults = {**defaults, **defaults[PEOPLE][self._number]}
        else:
            candidate = {**defaults, **self._pending}
            # A legacy entry without a saved choice cannot prove it used today's
            # sole remaining link. Require confirmation even for a single option.
            if user_input is not None or not selected_people(candidate):
                errors = await self._validate(candidate, self._entry.entry_id)
                if not errors and self._choices:
                    return await self.async_step_person()
        if user_input is not None and not errors:
            return await self._apply_settings(user_input)
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=_settings_schema(defaults),
            errors=errors,
        )

    async def async_step_manage(self, user_input=None) -> FlowResult:
        """Offer removal only if another selection will remain."""
        options = ["configure_person", "add_person"]
        if len(selected_people(self._original)) > 1:
            options.append("remove_person")
        return self.async_show_menu(step_id="manage", menu_options=options)

    async def _active_links(self) -> dict[str, str]:
        """Do not open a second session or rotate tokens behind a running client."""
        entry = self._entry
        runtime = self.hass.data.get(DOMAIN, {}).get(entry.entry_id)
        if runtime is not None:
            async with runtime["session_lock"]:
                if runtime.get("auth_failed"):
                    raise CarelinkAuthRejected
                return await runtime[CLIENT].available_links()
        account = {k: v for k, v in entry.data.items() if k not in PERSON_FIELDS}
        client = create_client(account, self.hass.config.path(), entry.entry_id)
        try:
            return await client.available_links()
        finally:
            await close_client(client, "CareLink client during link selection")

    async def async_step_add_person(self, user_input=None) -> FlowResult:
        """Recheck the link at submission, with uploads initially disabled."""
        try:
            links = await self._active_links()
        except (
            CarelinkUnavailable,
            CarelinkAuthRejected,
            httpx.HTTPError,
            TimeoutError,
        ):
            return self.async_abort(reason="cannot_load_links")
        if self._original is not self._entry.data:
            return self.async_abort(reason="selection_changed")
        existing = {p["patient_key"] for p in selected_people(self._original).values()}
        available = {k: v for k, v in links.items() if k not in existing}
        if user_input is not None:
            key = user_input["patient_key"]
            if key not in self._choices or key not in available:
                return self.async_abort(reason="unrelated_links")
            self._choices = {}
            number = self._original.get("next_person", 2)
            if number <= max(map(int, selected_people(self._original))):
                return self.async_abort(reason="selection_changed")
            self._number = str(number)
            self._pending = {"patient_key": key}
            if user_input["enable_nightscout"]:
                return await self.async_step_nightscout()
            return self._finish()
        if not available:
            return self.async_abort(reason="no_more_links")
        self._choices = available
        return self.async_show_form(
            step_id="add_person",
            data_schema=vol.Schema(
                {
                    vol.Required("patient_key"): _selector(available),
                    vol.Required("enable_nightscout", default=False): bool,
                }
            ),
        )

    async def _person_form(self, step: str) -> FlowResult:
        """Keep missing links selectable for disabling uploads or removal."""
        try:
            links = await self._active_links()
        except (
            CarelinkUnavailable,
            CarelinkAuthRejected,
            httpx.HTTPError,
            TimeoutError,
        ):
            links = {}
        if self._original is not self._entry.data:
            return self.async_abort(reason="selection_changed")
        labels = {}
        for number, person in selected_people(self._original).items():
            username = links.get(person["patient_key"])
            label = f"CareLink {number}"
            labels[number] = f"{label} · {username}" if username else label
        return self.async_show_form(
            step_id=step,
            data_schema=vol.Schema({vol.Required("person"): _selector(labels)}),
        )

    async def async_step_configure_person(self, user_input=None) -> FlowResult:
        """Pick the person whose Nightscout connection may be changed."""
        people = selected_people(self._original)
        if len(people) == 1:
            self._number = next(iter(people))
        elif user_input is None:
            return await self._person_form("configure_person")
        else:
            self._number = user_input["person"]
        return await self.async_step_reconfigure()

    async def async_step_remove_person(self, user_input=None) -> FlowResult:
        """Leave the other selections, uploader destinations and credentials intact."""
        if user_input is None:
            return await self._person_form("remove_person")
        entry = self._entry
        number = user_input["person"]
        if self._original is not entry.data or number not in entry.data[PEOPLE]:
            return self.async_abort(reason="selection_changed")
        people = dict(entry.data[PEOPLE])
        if len(people) < 2:
            return self.async_abort(reason="selection_changed")
        if not entry.state.recoverable:
            return self.async_abort(reason="cannot_remove")
        if entry.state == config_entries.ConfigEntryState.LOADED:
            if not await self.hass.config_entries.async_unload(entry.entry_id):
                return self.async_abort(reason="cannot_remove")
            if self._original is not entry.data:
                self.hass.config_entries.async_schedule_reload(entry.entry_id)
                return self.async_abort(reason="selection_changed")
        del people[number]
        scope = person_scope(entry.entry_id, number)
        async_remove_person(self.hass, entry.entry_id, scope)
        result = self.async_update_reload_and_abort(
            entry, data={**entry.data, PEOPLE: people}
        )
        await async_remove_uploads(self.hass, scope)
        return result

    async def _apply_settings(self, values: dict) -> FlowResult:
        for key in (SCAN_INTERVAL, READING_DELAY_MINUTES):
            if key in values:
                self._pending[key] = values[key]
        if values.get("enable_nightscout"):
            return await self.async_step_nightscout()
        return self._finish(disable_uploads=True)

    async def async_step_nightscout(self, user_input=None) -> FlowResult:
        """Only reuse a saved secret together with its original server."""
        if self._entry and self._original is not self._entry.data:
            return self.async_abort(reason="selection_changed")
        errors = {}
        if user_input is not None:
            url = user_input.get("nightscout_url", "").strip()
            secret = user_input.get("nightscout_api", "")
            saved = self._entry.data if self._entry else {}
            if self._number:
                saved = selected_people(saved).get(self._number, {})
            if (
                not url
                and not secret
                and saved.get("nightscout_url")
                and saved.get("nightscout_api")
            ):
                if not nightscout_needs_confirmation(saved):
                    return self._finish()
                error = "confirm_nightscout"
            else:
                # Even paths on one host may belong to different people.
                adding_person = (
                    self._number is not None and "patient_key" in self._pending
                )
                error = await validate_nightscout(
                    url,
                    secret,
                    redirect_allowed=redirect_check(
                        self._entry, adding_person=adding_person
                    ),
                )
            if not error:
                self._pending.update(nightscout_url=url, nightscout_api=secret)
                if nightscout_needs_confirmation(self._pending):
                    self._pending["nightscout_path_confirmed"] = True
                return self._finish()
            errors["base"] = error
        return self.async_show_form(
            step_id="nightscout",
            data_schema=vol.Schema(
                {
                    vol.Optional("nightscout_url"): str,
                    vol.Optional("nightscout_api"): _PASSWORD,
                }
            ),
            errors=errors,
        )

    def _finish(self, *, disable_uploads: bool = False) -> FlowResult:
        if self._entry is None:
            return self.async_create_entry(title="Carelink", data=self._pending)
        if self._original is not self._entry.data:
            return self.async_abort(reason="selection_changed")
        data = updated_settings(
            self._original, self._number, self._pending, disable_uploads=disable_uploads
        )
        return self.async_update_reload_and_abort(self._entry, data=data)


class WrongAccount(HomeAssistantError):
    """The replacement does not match the saved CareLink account."""


class InvalidAuth(HomeAssistantError):
    """The submitted credentials were rejected."""
