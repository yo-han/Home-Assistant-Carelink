# Preparing a CareLink release

## Release notes for the first version that includes #237

> **Review alarm templates before upgrading.** Decimal codes no longer match integer alarm messages. An unrecognised decimal or malformed code gives `UNKNOWN` in Home Assistant and `Unknown` in Nightscout. Templates that matched an incorrect reservoir message or decimal text may stop firing. Use the full `faultId` for a specific code or the existing **New active notification** blueprint action for all occurrences. Existing entity IDs, recognised integer codes and descriptive Simplera messages still work.
>
> **Nightscout** keeps existing notes. CareLink reuses recent upload fingerprints without extending their 25-hour lifetime. If two codes shared a timestamp and an old label, the original alarm may be ambiguous. When both are present, the unchanged label takes priority. If CareLink changes how it writes a code during the upgrade, Nightscout may receive one extra note on the first poll. Distinct codes can produce separate `Unknown` notes at the same time.

## Release steps

1. Set the integration version in `custom_components/carelink/manifest.json` to the exact proposed tag in a reviewed PR. Use the full version, for example `2027.1.0-rc1` for a test release and `2027.1.0` for the stable release. Do not reuse the candidate commit for a different version.
2. Run the tests on the minimum supported Home Assistant release (2024.12.0) and a recent stable release. Verify setup and entity registration after a fresh install and an upgrade. If the minimum changes, test the preceding Core release too, update `hacs.json`, the installation instructions and the package check together, and explain the impact first in the release notes.
3. After merge, check the exact commit you intend to release. From the repository root, set `commit` to the reviewed merge commit and `tag` to the intended release version. For example, with that commit checked out, run

   ```sh
   commit=$(git rev-parse HEAD)
   tag=2027.1.0-rc1
   archive=$(mktemp -d)/carelink.zip
   git archive --format=zip --output="$archive" "$commit" &&
     python3 scripts/check_release.py "$archive" "$tag"
   ```

4. If the check fails, correct the source in a PR and check the new commit. Otherwise prepare the GitHub release from the verified commit. Keep candidates marked as pre-releases. Leave published tags and assets unchanged.

The [Marketplace release guide](https://contributors.home-assistant.io/marketplace/guides/releases/) explains how Home Assistant uses the manifest, minimum version and release notes. The separate Token Generator app has its own version.
