"""Exercise the setup and reconfiguration forms without network access."""

import asyncio
import json
import logging
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import voluptuous as vol
from homeassistant.components.config.config_entries import ConfigManagerFlowResourceView
from homeassistant.components.file_upload import FileUploadData
from homeassistant.core import HomeAssistant

from custom_components.carelink import CarelinkClient, config_flow
from custom_components.carelink.api import LEGACY_AUTH_FILE, SHARED_AUTH_FILE

SAMPLE = "private-185@example.invalid"
UPLOAD = "1234567890abcdef1234567890abcdef"
SETTINGS = {"scan_interval": 90, "reading_delay_minutes": 25}
NIGHTSCOUT = {"nightscout_url": "https://example.invalid", "nightscout_api": SAMPLE}


@pytest.fixture
async def flow(monkeypatch, tmp_path):
    flow = config_flow.ConfigFlow()
    flow.hass = HomeAssistant(str(tmp_path))
    monkeypatch.setattr(flow.hass, "config_entries", MagicMock())
    entry = flow.hass.config_entries.async_get_entry.return_value
    entry.data = {"cl_token": "saved", "patientId": "selected", **SETTINGS}
    entry.entry_id = "sample"
    monkeypatch.setattr(CarelinkClient, "login", AsyncMock(return_value=True))
    monkeypatch.setattr(
        config_flow.NightscoutUploader, "reachServer", AsyncMock(return_value=True)
    )
    monkeypatch.setattr(CarelinkClient, "close", AsyncMock())
    monkeypatch.setattr(config_flow.NightscoutUploader, "close", AsyncMock())
    return flow


@pytest.fixture
def upload(flow, tmp_path):
    data = FileUploadData(tmp_path / "uploads", {UPLOAD: "logindata.json"})
    flow.hass.data["file_upload"] = data
    path = data.file_path(UPLOAD)
    path.parent.mkdir(parents=True)
    return path


def serialize(result):
    """Check what HA returns to the browser on both supported versions."""
    return ConfigManagerFlowResourceView(MagicMock())._prepare_result_json(result)


async def test_method_menu_and_missing_file_recheck(flow, tmp_path, mock_token_data):
    menu = await flow.async_step_user()
    assert menu["menu_options"] == ["shared", "upload", "manual"]
    with pytest.raises(vol.Invalid):
        menu["data_schema"]({"next_step_id": "settings"})
    assert not (await flow.async_step_shared())["data_schema"].schema
    missing = await flow.async_step_shared({})
    assert missing["step_id"] == "shared"
    assert missing["errors"] == {"base": "missing_file"}
    CarelinkClient.login.assert_not_awaited()

    source = tmp_path / SHARED_AUTH_FILE
    source.write_text(json.dumps({**mock_token_data, "unrelated": SAMPLE}))
    form = await flow.async_step_shared({})
    assert form["step_id"] == "settings"
    schema = form["data_schema"]
    assert schema({}) == {
        "scan_interval": 60,
        "reading_delay_minutes": 15,
        "enable_nightscout": False,
    }
    source.write_text("{}")
    result = await flow.async_step_settings(schema({}))
    assert result["data"] == {
        "login_source": "shared",
        "login_data": mock_token_data,
        "scan_interval": 60,
        "reading_delay_minutes": 15,
    }
    assert source.read_text() == "{}"
    assert result["title"] == "Carelink"
    CarelinkClient.login.assert_awaited_once()
    CarelinkClient.close.assert_awaited_once()
    config_flow.NightscoutUploader.reachServer.assert_not_awaited()
    result["result"] = MagicMock(as_json_fragment={"title": "Carelink"})
    assert "data" not in serialize(result)
    assert mock_token_data["access_token"] not in str(serialize(result))


@pytest.mark.parametrize(
    "contents",
    [b"\xff", b"[]", b"null", b"{", b'{"client_id":42}', b'"' + SAMPLE.encode() + b'"'],
)
async def test_invalid_upload_is_removed_and_private(flow, upload, contents, caplog):
    caplog.set_level(logging.DEBUG)
    upload.write_bytes(contents)
    result = await flow.async_step_upload({"file": UPLOAD})
    assert result["errors"] == {"base": "invalid_file"}
    assert result["step_id"] == "upload"
    assert not upload.parent.exists()
    assert SAMPLE not in str(serialize(result)) + caplog.text
    assert UPLOAD not in str(serialize(result))
    CarelinkClient.login.assert_not_awaited()


async def test_upload_removed_before_network_and_cancellation(
    flow, upload, mock_token_data, tmp_path
):
    upload.write_text(json.dumps(mock_token_data))
    shared = tmp_path / SHARED_AUTH_FILE
    shared.write_text("unchanged")
    form = await flow.async_step_upload()
    assert list(form["data_schema"].schema) == ["file"]
    assert serialize(form)["data_schema"][0]["selector"]["file"]["accept"].startswith(
        ".json"
    )
    submitted = form["data_schema"]({"file": UPLOAD})

    async def cancel():
        assert not upload.parent.exists()
        raise asyncio.CancelledError

    CarelinkClient.login.side_effect = cancel
    with pytest.raises(asyncio.CancelledError):
        await flow.async_step_upload(submitted)
    CarelinkClient.close.assert_awaited_once()
    assert shared.read_text() == "unchanged"
    assert not list(tmp_path.glob("carelink_logindata_*.json"))


@pytest.mark.parametrize("filename", [SHARED_AUTH_FILE, LEGACY_AUTH_FILE])
async def test_bad_file_does_not_fall_back(flow, tmp_path, mock_token_data, filename):
    source = tmp_path / filename
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text(json.dumps({**mock_token_data, "refresh_token": " "}))
    if filename == SHARED_AUTH_FILE:
        legacy = tmp_path / LEGACY_AUTH_FILE
        legacy.parent.mkdir(parents=True)
        legacy.write_text(json.dumps(mock_token_data))
    values = {"use_legacy_file": filename == LEGACY_AUTH_FILE}
    assert (await flow.async_step_shared(values))["errors"] == {"base": "invalid_file"}
    CarelinkClient.login.assert_not_awaited()


async def test_legacy_file_preserved(flow, tmp_path, mock_token_data):
    legacy = tmp_path / LEGACY_AUTH_FILE
    legacy.parent.mkdir(parents=True)
    legacy.write_text(json.dumps(mock_token_data))
    missing = await flow.async_step_shared({})
    assert missing["errors"] == {"base": "missing_file"}
    CarelinkClient.login.assert_not_awaited()
    form = missing["data_schema"]
    assert form({})["use_legacy_file"] is False
    await flow.async_step_shared(form({"use_legacy_file": True}))
    result = await flow.async_step_settings(SETTINGS)
    assert result["data"]["login_data"] == mock_token_data
    assert legacy.read_text() == json.dumps(mock_token_data)
    assert not (tmp_path / SHARED_AUTH_FILE).exists()


@pytest.mark.parametrize(
    "login,reason",
    [
        (False, "invalid_auth"),
        (config_flow.CarelinkUnavailable(), "cannot_connect"),
        (RuntimeError(SAMPLE), "unknown"),
    ],
)
async def test_manual_failure_reprompts_without_secrets(flow, login, reason, caplog):
    form = await flow.async_step_manual()
    fields = serialize(form)["data_schema"]
    assert all(
        f["selector"]["text"]["type"] == "password"
        for f in fields
        if f["name"].startswith("cl_")
    )
    data = {field["name"]: SAMPLE for field in fields}
    CarelinkClient.login.side_effect = [login]
    result = await flow.async_step_manual(form["data_schema"](data))
    assert result["step_id"] == "manual"
    assert result["errors"] == {"base": reason}
    assert SAMPLE not in str(serialize(result)) + caplog.text
    CarelinkClient.close.assert_awaited_once()


async def test_manual_minimum_and_nightscout_opt_in(flow):
    form = await flow.async_step_manual()
    data = {"cl_token": "a", "cl_refresh_token": "b", "cl_client_id": "c"}
    with pytest.raises(vol.Invalid):
        form["data_schema"]({"cl_token": "a"})
    assert (await flow.async_step_manual({**data, "cl_client_id": " "}))["errors"]
    CarelinkClient.login.assert_not_awaited()
    await flow.async_step_manual(form["data_schema"](data))
    nightscout = await flow.async_step_settings({**SETTINGS, "enable_nightscout": True})
    assert nightscout["step_id"] == "nightscout"
    assert list(nightscout["data_schema"].schema) == [
        "nightscout_url",
        "nightscout_api",
    ]
    assert (
        serialize(nightscout)["data_schema"][1]["selector"]["text"]["type"]
        == "password"
    )
    result = await flow.async_step_nightscout(
        {**NIGHTSCOUT, "nightscout_url": "  https://example.invalid "}
    )
    assert result["data"] == {
        **SETTINGS,
        **NIGHTSCOUT,
        "login_source": "manual",
        "login_data": {"access_token": "a", "refresh_token": "b", "client_id": "c"},
    }
    config_flow.NightscoutUploader.reachServer.assert_awaited_once()
    config_flow.NightscoutUploader.close.assert_awaited_once()


@pytest.mark.parametrize("step", ["settings", "reconfigure"])
async def test_polling_and_delay_fields(flow, step):
    flow.context = {"entry_id": "sample"}
    form = await getattr(flow, f"async_step_{step}")()
    if step == "reconfigure":
        assert form["menu_options"] == ["configure_person", "add_person"]
        form = await flow.async_step_configure_person()
    schema = form["data_schema"]
    assert list(schema.schema) == [
        "scan_interval",
        "reading_delay_minutes",
        "enable_nightscout",
    ]
    assert schema({})["scan_interval"] == (60 if step == "settings" else 90)
    assert schema({})["reading_delay_minutes"] == (15 if step == "settings" else 25)
    for field, low, high in (
        ("scan_interval", 30, 300),
        ("reading_delay_minutes", 1, 1440),
    ):
        for value in (low, high, str(low), str(high)):
            assert schema({field: value})[field] == int(value)
        for value in (low - 1, high + 1, low + 0.9, True, "invalid"):
            with pytest.raises(vol.Invalid):
                schema({field: value})


@pytest.mark.parametrize(
    "options",
    [
        {},
        {"nightscout_api": SAMPLE},
        {"nightscout_url": "https://other.invalid"},
        *[
            {**NIGHTSCOUT, "nightscout_url": url}
            for url in (
                "https://",
                "ftp://example.invalid",
                "invalid",
                "https://a@b",
                "https://a?b",
                "https://a#b",
                "https://a:100000",
                "https://a\\b",
                "https://a b",
            )
        ],
    ],
)
async def test_reject_invalid_pair_before_contact(flow, options):
    await flow.async_step_settings({**SETTINGS, "enable_nightscout": True})
    result = await flow.async_step_nightscout(options)
    assert result["errors"] == {"base": "invalid_nightscout"}
    assert SAMPLE not in str(serialize(result))
    config_flow.NightscoutUploader.reachServer.assert_not_awaited()


@pytest.mark.parametrize("failure", [False, httpx.ReadTimeout(SAMPLE)])
async def test_nightscout_unreachable_keeps_running_entry(
    flow, failure, monkeypatch, caplog
):
    flow.context = {"entry_id": "sample"}
    entry = flow.hass.config_entries.async_get_entry.return_value
    orig = {**entry.data, **NIGHTSCOUT}
    entry.data = orig.copy()
    save = MagicMock()
    monkeypatch.setattr(flow, "async_update_reload_and_abort", save)
    config_flow.NightscoutUploader.reachServer.side_effect = [failure]
    form = await flow.async_step_reconfigure({**SETTINGS, "enable_nightscout": True})
    assert SAMPLE not in str(serialize(form))
    changed = {"nightscout_url": "https://another.invalid"}
    assert (await flow.async_step_nightscout(changed))["errors"] == {
        "base": "invalid_nightscout"
    }
    config_flow.NightscoutUploader.reachServer.assert_not_awaited()
    result = await flow.async_step_nightscout({**changed, "nightscout_api": SAMPLE})
    assert result["errors"] == {"base": "nightscout_unreachable"}
    assert SAMPLE not in str(serialize(result)) + caplog.text
    config_flow.NightscoutUploader.close.assert_awaited_once()
    save.assert_not_called()
    assert entry.data == orig


@pytest.mark.parametrize(
    "destination",
    [
        {"nightscout_url": "https://EXAMPLE.invalid/normal"},
        {
            "nightscout_url": "https://example.invalid/Confirmed",
            "nightscout_path_confirmed": True,
        },
    ],
)
async def test_reconfigure_preserves_or_disables_nightscout(
    flow, monkeypatch, destination
):
    flow.context = {"entry_id": "sample"}
    entry = flow.hass.config_entries.async_get_entry.return_value
    flow.hass.data["carelink"] = {"sample": {}}
    entry.data = {**entry.data, **NIGHTSCOUT, **destination}
    save = MagicMock()
    monkeypatch.setattr(flow, "async_update_reload_and_abort", save)
    await flow.async_step_reconfigure()
    form = await flow.async_step_configure_person()
    assert form["data_schema"]({})["enable_nightscout"] is True
    assert SAMPLE not in str(serialize(form))
    await flow.async_step_reconfigure({"scan_interval": 120, "enable_nightscout": True})
    await flow.async_step_nightscout({})
    save.assert_called_once_with(entry, data={**entry.data, "scan_interval": 120})
    await flow.async_step_reconfigure({**SETTINGS, "enable_nightscout": False})
    assert save.call_args.kwargs["data"] == {
        "cl_token": "saved",
        "patientId": "selected",
        **SETTINGS,
    }
    CarelinkClient.login.assert_not_awaited()
    config_flow.NightscoutUploader.reachServer.assert_not_awaited()


def test_all_languages_cover_menu_help_errors_and_fields():
    folder = Path(config_flow.__file__).parent
    template = json.loads((folder / "strings.json").read_text())["config"]
    for path in (folder / "translations").glob("*.json"):
        translations = json.loads(path.read_text())
        config = translations["config"]
        assert config["abort"].keys() == template["abort"].keys()
        for issue in ("confirm_link", "link_unavailable"):
            assert translations["issues"][issue]["title"]
            assert translations["issues"][issue]["description"]
        assert config["error"].keys() == template["error"].keys()
        assert config["step"].keys() == template["step"].keys()
        assert config["step"]["user"]["menu_options"].keys() == {
            "shared",
            "manual",
            "upload",
        }
        assert (
            config["step"]["reauth_confirm"]["menu_options"]
            == config["step"]["user"]["menu_options"]
        )
        assert set(config["step"]["manage"]["menu_options"]) == {
            "configure_person",
            "add_person",
            "remove_person",
        }
        assert config["error"]["wrong_account"]
        assert config["abort"]["reauth_successful"]
        for step, expected in template["step"].items():
            actual = config["step"][step]
            assert actual["description"]
            assert expected.get("data", {}).keys() == actual.get("data", {}).keys()


async def test_cancel_after_valid_upload_creates_no_files_or_entry(
    flow, upload, tmp_path, mock_token_data
):
    upload.write_text(json.dumps(mock_token_data))
    form = await flow.async_step_upload({"file": UPLOAD})
    assert form["step_id"] == "settings"
    flow.async_remove()
    assert not flow._pending
    assert not upload.exists()
    assert not list(tmp_path.glob("carelink_logindata*.json"))
    flow.hass.config_entries.async_update_entry.assert_not_called()


@pytest.mark.parametrize("size", [65536, 65537])
async def test_upload_size_limit(flow, upload, mock_token_data, size):
    contents = json.dumps(mock_token_data)
    upload.write_bytes(contents.encode().ljust(size))
    result = await flow.async_step_upload({"file": UPLOAD})
    assert result["step_id"] == ("settings" if size == 65536 else "upload")
    assert not upload.exists()
