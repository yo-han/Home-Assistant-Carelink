"""Verify the CareLink allowlist and Home Assistant's complete diagnostics response."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from homeassistant import bootstrap, loader
from homeassistant.components import diagnostics as ha_diagnostics
from homeassistant.components import http
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import MAJOR_VERSION, MINOR_VERSION
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import Unauthorized
from homeassistant.helpers import issue_registry as ir

from custom_components.carelink import diagnostics, repair_id
from custom_components.carelink.const import (
    COORDINATOR,
    DOMAIN,
    NightscoutStatus,
    RefreshStatus,
)

from . import test_multiple_links as multi

service = multi.service
household = multi.household


def _check_filename(response, entry_id):
    assert response.headers["Content-Disposition"] == (
        f'attachment; filename="config_entry-carelink-{entry_id}.json"'
    )


def _entry(marker, interval):
    return SimpleNamespace(
        entry_id=f"synthetic-entry-{marker.removeprefix('private-')}",
        domain=DOMAIN,
        state=ConfigEntryState.LOADED,
        title=f"title-{marker}",
        unique_id=f"person-{marker}",
        data={
            "scan_interval": interval,
            "patientId": f"person-{marker}",
            "patient_key": f"key-{marker}",
            "cl_client_id": f"client-{marker}",
            "cl_token": f"legacy-{marker}",
            "nightscout_url": f"https://{marker}.invalid",
            "nightscout_api": f"secret-{marker}",
            "login_data": {
                "access_token": f"token-{marker}",
                "refresh_token": f"refresh-{marker}",
            },
        },
    )


@pytest.mark.parametrize(
    "state",
    [
        ConfigEntryState.NOT_LOADED,
        ConfigEntryState.SETUP_RETRY,
        ConfigEntryState.SETUP_ERROR,
    ],
)
async def test_no_coordinator(state):
    entry = _entry("private", 60)
    entry.state = state
    entry.data = {"scan_interval": "private"}
    assert await diagnostics._entry_snapshot(SimpleNamespace(data={}), entry) == {
        "entry_state": state.value,
        "poll_interval_seconds": None,
        "carelink_refresh": "not_run",
        "nightscout_upload": "disabled",
    }


@pytest.mark.parametrize(
    ("confirmed", "expected"), [(False, "disabled"), (True, "not_run")]
)
async def test_upload_confirmation_during_setup_retry(confirmed, expected):
    """Report a paused destination as disabled even before setup succeeds."""
    entry = _entry("private-retry", 60)
    entry.state = ConfigEntryState.SETUP_RETRY
    entry.data["nightscout_url"] += "/Group"
    if confirmed:
        entry.data["nightscout_path_confirmed"] = True
    result = await diagnostics._entry_snapshot(SimpleNamespace(data={}), entry)
    assert result["nightscout_upload"] == expected


async def test_shared_upload_confirmation_during_setup_retry():
    """Each selection has its own confirmed or paused destination."""
    entry = _entry("private-retry", 60)
    entry.state = ConfigEntryState.SETUP_RETRY
    entry.data["nightscout_url"] += "/Group"
    entry.data = {
        "scan_interval": 60,
        "people": {
            "1": entry.data,
            "2": {**entry.data, "nightscout_path_confirmed": True},
        },
    }
    result = await diagnostics._entry_snapshot(SimpleNamespace(data={}), entry)
    assert result["people"] == [
        {"carelink_refresh": "not_run", "nightscout_upload": "disabled"},
        {"carelink_refresh": "not_run", "nightscout_upload": "not_run"},
    ]


@pytest.mark.parametrize("outcome", list(NightscoutStatus))
async def test_upload_states_and_unexpected_values(outcome):
    entry = _entry("private", 60)
    coordinator = SimpleNamespace(
        refresh_status="private-failure", nightscout_status=outcome
    )
    hass = SimpleNamespace(data={DOMAIN: {entry.entry_id: {COORDINATOR: coordinator}}})
    result = await diagnostics._entry_snapshot(hass, entry)
    assert result["carelink_refresh"] == "not_run"
    assert result["nightscout_upload"] == outcome.value
    coordinator.nightscout_status = "private-error"
    assert (await diagnostics._entry_snapshot(hass, entry))[
        "nightscout_upload"
    ] == "not_run"


@pytest.mark.parametrize("at_startup", [False, True])
async def test_complete_download(tmp_path, at_startup):
    """Use Core's admin check, manifest, metadata, issue filter and JSON encoder."""
    handler = getattr(diagnostics, "async_get_config_entry_diagnostics", None)
    if (MAJOR_VERSION, MINOR_VERSION) < (2026, 5):
        assert handler is None
        return
    from homeassistant.setup import SetupPhases, async_start_setup

    assert callable(handler)
    root = Path(__file__).resolve().parents[1]
    (tmp_path / "custom_components").symlink_to(
        root / "custom_components", target_is_directory=True
    )
    hass = HomeAssistant(str(tmp_path))
    loader.async_setup(hass)
    hass.config.skip_pip = True
    try:
        with patch.object(bootstrap, "DEFAULT_INTEGRATIONS", set()):
            assert await bootstrap.async_from_config_dict({}, hass) is hass
        entries = [_entry("private-alpha", 60), _entry("private-beta", 120)]
        if at_startup:
            # Core records the setup time by entry ID during startup only.
            for entry in entries:
                with async_start_setup(
                    hass,
                    integration=entry.domain,
                    phase=SetupPhases.CONFIG_ENTRY_SETUP,
                    group=entry.entry_id,
                ):
                    pass
        await hass.async_start()
        hass.config.internal_url = "https://private-home.invalid"
        hass.config.external_url = "https://private-external.invalid"
        hass.config.location_name = "private-home"
        by_id = {entry.entry_id: entry for entry in entries}
        hass.data[DOMAIN] = {}
        for entry in entries:
            hass.data[DOMAIN][entry.entry_id] = {
                COORDINATOR: SimpleNamespace(
                    refresh_status=RefreshStatus.SUCCESS,
                    nightscout_status=NightscoutStatus.SUCCESS,
                    last_exception=ValueError(entry.title),
                    data={
                        entry.title: {
                            "sg": 123456789,
                            "serial": entry.unique_id,
                            "treatment": "private-bolus",
                            "alarm": "private-warning",
                            "timestamp": "2088-01-02T03:04:05Z",
                        }
                    },
                )
            }
        other = hass.data[DOMAIN][entries[1].entry_id][COORDINATOR]
        other.refresh_status = RefreshStatus.FAILURE
        other.nightscout_status = NightscoutStatus.PARTIAL_FAILURE
        ir.async_create_issue(
            hass,
            "homeassistant",
            "private-reauth",
            is_fixable=True,
            severity=ir.IssueSeverity.ERROR,
            translation_key="reauth",
            translation_placeholders={"name": entries[1].title},
        )
        issue_id = repair_id("link", entries[1].entry_id)
        ir.async_create_issue(
            hass,
            DOMAIN,
            issue_id,
            is_fixable=False,
            severity=ir.IssueSeverity.ERROR,
            translation_key="link_unavailable",
            translation_placeholders={"name": entries[1].title},
            data={"reason": "private-exception"},
        )
        hass.data[ha_diagnostics.DOMAIN] = ha_diagnostics.DiagnosticsData(
            platforms={
                DOMAIN: ha_diagnostics.DiagnosticsPlatformData(
                    config_entry_diagnostics=handler,
                    device_diagnostics=None,
                )
            }
        )
        view = ha_diagnostics.DownloadDiagnosticsView()
        request = MagicMock()
        request.app = {http.KEY_HASS: hass}
        request.__getitem__.return_value = SimpleNamespace(is_admin=False)
        with pytest.raises(Unauthorized):
            await view.get(request, "config_entry", entries[0].entry_id)
        request.__getitem__.return_value = SimpleNamespace(is_admin=True)
        with patch.object(
            hass.config_entries, "async_get_entry", side_effect=by_id.get
        ):
            for entry, refresh, upload, interval in (
                (entries[0], "success", "success", 60),
                (entries[1], "failure", "partial_failure", 120),
            ):
                response = await view.get(request, "config_entry", entry.entry_id)
                assert response.status == 200
                payload = json.loads(response.text)
                _check_filename(response, entry.entry_id)
                timings = payload["setup_times"]
                assert set(timings) == (set(by_id) if at_startup else set())
                for timing in timings.values():
                    assert set(timing) == {"config_entry_setup"}
                    assert isinstance(timing["config_entry_setup"], (float, int))
                document = json.dumps(payload)
                for local_id in by_id:
                    assert document.count(local_id) == int(at_startup)
                    assert response.text.count(local_id) == int(at_startup)
                # Core includes all Repairs in the domain, even for the other entry.
                (issue,) = payload["issues"]
                assert issue["domain"] == DOMAIN
                assert issue["issue_id"] == issue_id
                assert issue["is_persistent"] is False
                assert issue.get("config_entry_id") is None
                assert issue.get("config_subentry_id") is None
                assert "data" not in issue
                assert "translation_placeholders" not in issue
                assert payload["integration_manifest"]["version"]
                assert payload["home_assistant"]["version"]
                assert payload["data"] == {
                    "poll_interval_seconds": interval,
                    "entry_state": "loaded",
                    "carelink_refresh": refresh,
                    "nightscout_upload": upload,
                }
                assert "://" not in json.dumps(payload["data"])
                for marker in ("private-", "123456789", "2088-01-02", ".invalid"):
                    assert marker not in document
    finally:
        await hass.async_stop(force=True)


async def test_separate_outcomes_after_restart(tmp_path, household):
    """Check all JSON fields for a shared account with one missing link."""
    if (MAJOR_VERSION, MINOR_VERSION) < (2026, 5):
        return
    from custom_components.carelink.api import patient_key

    from .test_multiple_links import (
        FIRST,
        SECOND,
        SOURCES,
        active,
        add_second,
        install,
        running_blueprint,
    )

    readings, responses, requests, sent, _ = household
    async with running_blueprint(tmp_path, "readings", SOURCES) as hass:
        entry = await install(hass)
        await add_second(hass, entry, upload=True)
        eid = entry.entry_id
    responses["/links/patients"] = active(FIRST)
    async with running_blueprint(tmp_path, "readings", SOURCES) as hass:
        hass.data[ha_diagnostics.DOMAIN] = ha_diagnostics.DiagnosticsData(
            platforms={
                DOMAIN: ha_diagnostics.DiagnosticsPlatformData(
                    config_entry_diagnostics=diagnostics.async_get_config_entry_diagnostics,
                    device_diagnostics=None,
                )
            }
        )
        request = MagicMock()
        request.app = {http.KEY_HASS: hass}
        request.__getitem__.return_value = SimpleNamespace(is_admin=True)
        view = ha_diagnostics.DownloadDiagnosticsView()
        calls = (len(requests), len(sent))
        response = await view.get(request, "config_entry", eid)
        assert response.status == 200
        assert calls == (len(requests), len(sent))
        payload = json.loads(response.text)
        assert payload["data"] == {
            "entry_state": "loaded",
            "poll_interval_seconds": 60,
            "people": [
                {"carelink_refresh": "success", "nightscout_upload": "no_new_records"},
                {"carelink_refresh": "failure", "nightscout_upload": "not_run"},
            ],
        }
        assert len(payload["issues"]) == 1
        assert eid in payload["setup_times"]
        assert response.text.count(eid) == 1
        _check_filename(response, eid)
        for marker in (
            FIRST,
            SECOND,
            patient_key(FIRST),
            patient_key(SECOND),
            "private-",
            ".invalid",
            readings[FIRST]["lastConduitDateTime"],
        ):
            assert marker not in response.text
