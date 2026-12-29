"""Config flow for carelink integration."""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import urlparse

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResult
from homeassistant.exceptions import HomeAssistantError

from . import close_client, create_client
from .api import CarelinkUnavailable, redacted_exception
from .const import (
    DEFAULT_READING_DELAY_MINUTES,
    DOMAIN,
    READING_DELAY_MINUTES,
    SCAN_INTERVAL,
)
from .nightscout_uploader import NightscoutUploader

_LOGGER = logging.getLogger(__name__)


_AUTH_FIELDS = (
    "cl_token",
    "cl_refresh_token",
    "cl_client_id",
    "cl_client_secret",
    "cl_mag_identifier",
    "patientId",
)
_NIGHTSCOUT_FIELDS = ("nightscout_url", "nightscout_api")


async def validate_input(
    hass: HomeAssistant, data: dict[str, Any], entry_id: str | None = None
) -> None:
    """Normalize optional settings and verify the configured connections."""
    for field in _AUTH_FIELDS + _NIGHTSCOUT_FIELDS:
        data.setdefault(field, None)

    # Reconfiguring a running entry leaves the CareLink credentials unchanged.
    # A second login could rotate the credentials behind the active client's back.
    if entry_id is None or entry_id not in hass.data.get(DOMAIN, {}):
        client = create_client(data, hass.config.path(), entry_id)
        try:
            if not await client.login():
                raise InvalidAuth
        finally:
            await close_client(client, "CareLink client during validation")

    url = data["nightscout_url"]
    secret = data["nightscout_api"]
    if url:
        url = url.strip()
        data["nightscout_url"] = url
    if not url and not secret:
        return
    if not url or not secret:
        raise CannotConnect

    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise CannotConnect

    uploader = NightscoutUploader(url, secret)
    try:
        if not await uploader.reachServer():
            raise CannotConnect
    finally:
        await close_client(uploader, "Nightscout uploader during validation")


class ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Set up CareLink or edit Nightscout, polling and reading delay settings."""

    VERSION = 1

    def _get_schema(
        self, defaults: dict[str, Any] | None = None, include_auth: bool = True
    ) -> vol.Schema:
        """Show credentials and patient selection only on initial setup."""
        defaults = defaults or {}
        fields = (
            _AUTH_FIELDS + _NIGHTSCOUT_FIELDS if include_auth else _NIGHTSCOUT_FIELDS
        )
        schema = {
            vol.Optional(
                field, description={"suggested_value": defaults.get(field, "")}
            ): str
            for field in fields
        }
        schema[
            vol.Required(
                SCAN_INTERVAL,
                description={"suggested_value": defaults.get(SCAN_INTERVAL, 60)},
            )
        ] = vol.All(vol.Coerce(int), vol.Range(min=30, max=300))
        # Parse as text first so int() cannot truncate floats or accept True as 1.
        schema[
            vol.Required(
                READING_DELAY_MINUTES,
                default=defaults.get(
                    READING_DELAY_MINUTES, DEFAULT_READING_DELAY_MINUTES
                ),
            )
        ] = vol.All(vol.Coerce(str), vol.Coerce(int), vol.Range(min=1, max=1440))
        return vol.Schema(schema)

    async def _validate(
        self, data: dict[str, Any], entry_id: str | None = None
    ) -> dict[str, str]:
        """Map connection failures to the same form errors in both steps."""
        try:
            await validate_input(self.hass, data, entry_id)
        except (CannotConnect, CarelinkUnavailable):
            return {"base": "cannot_connect"}
        except InvalidAuth:
            return {"base": "invalid_auth"}
        except Exception as error:
            _LOGGER.error(
                "Unexpected configuration error", exc_info=redacted_exception(error)
            )
            return {"base": "unknown"}
        return {}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle the initial step."""
        errors = {}
        if user_input is not None:
            errors = await self._validate(user_input)
            if not errors:
                return self.async_create_entry(title="Carelink", data=user_input)
        return self.async_show_form(
            step_id="user",
            data_schema=self._get_schema(user_input),
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Validate changes with the saved credentials and patient selection."""
        entry = self.hass.config_entries.async_get_entry(self.context["entry_id"])
        errors = {}
        if user_input is not None:
            full_config = {**entry.data, **user_input}
            errors = await self._validate(full_config, entry.entry_id)
            if not errors:
                return self.async_update_reload_and_abort(entry, data=full_config)
        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self._get_schema(
                user_input or dict(entry.data), include_auth=False
            ),
            errors=errors,
        )


class CannotConnect(HomeAssistantError):
    """Error to indicate we cannot connect."""


class InvalidAuth(HomeAssistantError):
    """Error to indicate there is invalid auth."""
