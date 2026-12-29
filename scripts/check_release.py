"""Validate the CareLink metadata in a release source ZIP before publishing."""

import argparse
import json
import re
from pathlib import Path
from zipfile import ZipFile

MINIMUM_HA = "2024.12.0"
MANIFEST = "custom_components/carelink/manifest.json"


def check_release(path: Path, tag: str) -> None:
    """Check a git archive or the same archive with GitHub's top-level folder."""
    with ZipFile(path) as archive:
        manifests = [
            name
            for name in archive.namelist()
            if name == MANIFEST or name.endswith("/" + MANIFEST)
        ]
        if len(manifests) != 1:
            raise ValueError("Expected one CareLink manifest")
        name = manifests[0]
        prefix = name.removesuffix(MANIFEST)
        manifest = json.loads(archive.read(name))
        hacs = json.loads(archive.read(prefix + "hacs.json"))

    if manifest.get("domain") != "carelink":
        raise ValueError("Expected the carelink integration")
    if not re.fullmatch(r"[0-9]{4}\.[0-9]+\.[0-9]+(?:-rc[1-9][0-9]*)?", tag):
        raise ValueError(f"Invalid release version {tag}")
    if manifest.get("version") != tag:
        raise ValueError(f"Packaged manifest version must match {tag}")
    if hacs.get("homeassistant") != MINIMUM_HA:
        raise ValueError(f"Expected minimum Home Assistant version {MINIMUM_HA}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("tag")
    args = parser.parse_args()
    check_release(args.archive, args.tag)
    print(f"Verified CareLink {args.tag} for Home Assistant {MINIMUM_HA} or later")
