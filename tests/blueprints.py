"""Run shipped automation blueprints in an isolated Home Assistant profile."""

from contextlib import asynccontextmanager
from pathlib import Path
from shutil import copyfile
from unittest.mock import patch

import yaml
from homeassistant import bootstrap, loader
from homeassistant.core import HomeAssistant

ROOT = Path(__file__).resolve().parents[1]


@asynccontextmanager
async def running_blueprint(config_dir: Path, name: str, inputs: dict, *, record=False):
    """Import the actual blueprint and start Home Assistant with no live accounts."""
    path = Path("carelink", f"{name}.yaml")
    relative = Path("blueprints", "automation", path)
    (config_dir / relative.parent).mkdir(parents=True, exist_ok=True)
    copyfile(ROOT / relative, config_dir / relative)
    components = config_dir / "custom_components"
    if not components.exists():
        components.symlink_to(ROOT / "custom_components", target_is_directory=True)
    config = {
        "automation": [
            {
                "id": "test_blueprint",
                "alias": "Test blueprint",
                "use_blueprint": {"path": str(path), "input": inputs},
            }
        ]
    }
    if record:
        config["recorder"] = {"commit_interval": 0}
    (config_dir / "configuration.yaml").write_text(yaml.safe_dump(config))

    hass = HomeAssistant(str(config_dir))
    loader.async_setup(hass)
    hass.config.skip_pip = True
    # The setup wizard's file selector depends on HTTP. Blueprint tests
    # never import a login file and must not bind the host's HTTP port.
    hass.config.components.add("file_upload")
    try:
        # Keep the real automation and blueprint integrations, skip unrelated
        # default components such as discovery, analytics and the HTTP server.
        with patch.object(bootstrap, "DEFAULT_INTEGRATIONS", set()):
            assert await bootstrap.async_from_config_dict(config, hass) is hass
        await hass.async_start()
        await hass.async_block_till_done()
        assert hass.states.is_state("automation.test_blueprint", "on")
        yield hass
    finally:
        await hass.async_stop(force=True)
