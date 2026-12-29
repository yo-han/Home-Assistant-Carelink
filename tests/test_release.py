"""Check the files that ship in CareLink release archives."""

import json
from pathlib import Path
from zipfile import ZipFile

import pytest

from scripts.check_release import check_release

ROOT = Path(__file__).resolve().parents[1]


def package(tmp_path, version, minimum="2024.12.0", prefix=""):
    path = tmp_path / "source.zip"
    with ZipFile(path, "w") as archive:
        archive.writestr(
            prefix + "custom_components/carelink/manifest.json",
            json.dumps({"domain": "carelink", "version": version}),
        )
        archive.writestr(prefix + "hacs.json", json.dumps({"homeassistant": minimum}))
    return path


@pytest.mark.parametrize("version", ["2027.1.0", "2027.1.0-rc1"])
@pytest.mark.parametrize("prefix", ["", "Home-Assistant-Carelink-2027.1.0/"])
def test_release_versions(tmp_path, version, prefix):
    check_release(package(tmp_path, version, prefix=prefix), version)


@pytest.mark.parametrize("tag", ["2027.2.0", "2027.1.0-rc1", "2027.1.0-rc2"])
def test_mismatched_tag(tmp_path, tag):
    with pytest.raises(ValueError, match="version"):
        check_release(package(tmp_path, "2027.1.0"), tag)


@pytest.mark.parametrize("version", ["latest", "2027.1.0-rc", "2027.1.0-rc0"])
def test_invalid_tag_even_if_manifest_matches(tmp_path, version):
    with pytest.raises(ValueError, match="Invalid release version"):
        check_release(package(tmp_path, version), version)


def test_wrong_minimum(tmp_path):
    with pytest.raises(ValueError, match="minimum"):
        check_release(package(tmp_path, "2027.1.0", "2023.1.0"), "2027.1.0")


def test_installation_metadata(tmp_path):
    path = tmp_path / "source.zip"
    manifest = "custom_components/carelink/manifest.json"
    with ZipFile(path, "w") as archive:
        for name in (manifest, "hacs.json"):
            archive.write(ROOT / name, name)
    check_release(path, json.loads((ROOT / manifest).read_text())["version"])
