"""Exercise the login tools without a browser, credentials or network access."""

import importlib.util
import json
import sys
from pathlib import Path
from unittest.mock import Mock

import pytest

ROOT = Path(__file__).parents[1]
SAMPLE = "sample-170@example.invalid"
ENDPOINT = (
    {
        "client": {
            "client_id": "client",
            "scope": "test",
            "redirect_uri": "app://redirect",
            "audience": "test",
        },
        "system_endpoints": {
            "authorization_endpoint_path": "/authorize",
            "token_endpoint_path": "/token",
        },
    },
    "https://example.invalid",
    True,
)


def load_tool(path, monkeypatch):
    for name in (
        "seleniumwire",
        "selenium.webdriver.firefox.options",
        "selenium.webdriver.firefox.service",
        "selenium.common.exceptions",
    ):
        monkeypatch.setitem(sys.modules, name, Mock())
    spec = importlib.util.spec_from_file_location("login_tool", ROOT / path)
    tool = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(tool)
    tool.requests = Mock()
    tool.do_captcha = Mock(return_value=(SAMPLE, None))
    return tool


@pytest.mark.parametrize("tool_name", ["addon", "cli", "utils"])
@pytest.mark.parametrize("status", [200, 401])
def test_token_exchange_output(
    tool_name, status, tmp_path, monkeypatch, capsys, caplog
):
    monkeypatch.chdir(tmp_path)
    output = tmp_path / "logindata.json"
    if tool_name == "addon":
        tool = load_tool(
            "carelink-token-generator/rootfs/app/carelink_auth.py", monkeypatch
        )
        auth = tool.CarelinkAuth(output_file=str(output))
        auth._resolve_endpoint_config = Mock(return_value=ENDPOINT)
        auth._do_captcha = tool.do_captcha
        exchange = auth.login
        error_class = tool.CarelinkAuthError
    elif tool_name == "cli":
        tool = load_tool("token-tool/carelink_login.py", monkeypatch)

        def exchange():
            return tool.do_login_auth0(ENDPOINT, str(output))

        error_class = tool.CarelinkLoginError
    else:
        tool = load_tool("utils/carelink_carepartner_api_login.py", monkeypatch)

        def exchange():
            return tool.do_login_auth0(ENDPOINT)

        error_class = tool.CarelinkLoginError

    body = {"access_token": SAMPLE, "token_type": "Bearer", "expires_in": 60}
    response = tool.requests.post.return_value
    response.status_code = status
    response.text = json.dumps(body)
    response.json.return_value = body
    if status == 200:
        assert exchange()
        assert json.loads(output.read_text())["access_token"] == SAMPLE
    else:
        with pytest.raises(error_class) as exc:
            exchange()
        assert SAMPLE not in str(exc.value)
        assert not output.exists()
    assert tool.requests.post.call_args.kwargs["data"]["code"] == SAMPLE
    captured = capsys.readouterr()
    assert SAMPLE not in captured.out + captured.err + caplog.text


@pytest.fixture
def server(monkeypatch):
    flask = Mock()
    flask.Flask.return_value.route.return_value = lambda view: view
    flask.jsonify = lambda data: data
    monkeypatch.setitem(sys.modules, "flask", flask)
    monkeypatch.setitem(sys.modules, "carelink_auth", Mock())
    return load_tool("carelink-token-generator/rootfs/app/server.py", monkeypatch)


def test_addon_auth_error(server, caplog):
    server.get_region = Mock(return_value="eu")
    server.CarelinkAuth.return_value.login.side_effect = RuntimeError(SAMPLE)
    server.threading = Mock()
    server.start_auth()
    server.threading.Thread.call_args.kwargs["target"]()
    assert server.status()["status"] == "error"
    assert "Authentication error" in caplog.text
    assert SAMPLE not in caplog.text + str(server.status())


def test_addon_input_error(server, caplog):
    import subprocess

    server.request.get_json.return_value = {"text": SAMPLE}
    server.subprocess = Mock()
    server.subprocess.run.side_effect = subprocess.CalledProcessError(
        1, ["xdotool", "type", "--", SAMPLE]
    )
    body, status = server.send_text()
    assert server.subprocess.run.call_args.args[0][-1] == SAMPLE
    assert status == 500
    assert "Failed to send text" in caplog.text
    assert SAMPLE not in str(body) + caplog.text
