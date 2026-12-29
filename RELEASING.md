# Preparing a CareLink release

## Release notes for the first version that includes #230

Put this upgrade notice at the top of the GitHub release notes.

> **Nightscout users, check your pump battery dashboards and alerts.** Change `pump.battery.voltage` to `pump.battery.percent` and review your thresholds in percent. Earlier uploads put the phone's battery percentage in the voltage field. New uploads use the pump's percentage and omit the phone's battery status. If the pump percentage is missing or invalid, the upload omits the battery. Existing Nightscout records and Home Assistant entities stay unchanged.
>
> Check `PUMP_WARN_BATT_P` and `PUMP_URGENT_BATT_P` in Nightscout. The uploader preserves 0%, but some versions of Nightscout's pump plugin can skip a zero reading and its alert.

## Release notes for the first version that includes #231

Include this notice with the upgrade instructions.

> **Check automations that use the pump model or battery triggers.** Home Assistant now uses one model code for the device page, the Model number sensor and battery checks. If CareLink sends contradictory or malformed codes, the model becomes unknown and phone and transmitter battery triggers stop until a valid update identifies the pump again. Valid glucose and pump battery readings, entity IDs and history are unaffected.

## Release notes for the first version that includes the Nightscout change from #233

> **Nightscout glucose uploads** now skip readings whose own sensor status is missing or invalid. You may see gaps during warm-up or a sensor change. This check requires no configuration and leaves existing Nightscout records unchanged.

## Release notes for the first version that includes the changes from #235

Include this upgrade notice alongside the other Nightscout changes.

> **Check dashboards and automations for all pump models.** Home Assistant shows an unknown trend when there is no usable glucose reading. Samples need their own valid sensor state, numeric value and measurement time. Missing or invalid reservoir, active insulin and suspension fields can appear as unknown and be omitted from Nightscout. A single valid pump model code now works for device status. A missing, invalid or conflicting model skips that status upload. Valid glucose entries still go through. The Nightscout result may show a partial failure until the model is clear again.
>
> **Switching from a 780G to a MiniMed Flex** with the same linked person requires no entry migration in our simulations. Keep your existing configuration and verify the person, destination and successive glucose times before using automations. We tested the existing data format with simulated EU and US accounts. Live compatibility remains unconfirmed for both Simplera Sync in Europe and Instinct in the US.

## Release notes for the first version that includes the changes from #236

> **Check pump battery automations on all models.** The existing entity now accepts only a numeric pump percentage from 0 to 100. Missing or invalid values, including negative numbers and numeric strings, show as `unknown`. A genuine 0% still works. A low reading after an unknown state can miss a threshold alert. Add a separate trigger for `unknown` if needed.
>
> No entity migration is required. Flex battery fields remain unconfirmed. Phone and transmitter levels stay unknown on Flex, and time remaining is never converted into a pump percentage.

## Release notes for the first version that includes #237

> **Review alarm templates before upgrading.** Decimal codes no longer match integer alarm messages. An unrecognised decimal or malformed code gives `UNKNOWN` in Home Assistant and `Unknown` in Nightscout. Templates that matched an incorrect reservoir message or decimal text may stop firing. Use the full `faultId` for a specific code or the existing **New active notification** blueprint action for all occurrences. Existing entity IDs, recognised integer codes and descriptive Simplera messages still work.
>
> **Nightscout** keeps existing notes. CareLink reuses recent upload fingerprints without extending their 25-hour lifetime. If two codes shared a timestamp and an old label, the original alarm may be ambiguous. When both are present, the unchanged label takes priority. Distinct codes can produce separate `Unknown` notes at the same time.

## Release notes for the first version that includes #238

> **Review status and battery automations.** The **Model number** sensor now exposes `feature_support` for each linked person. Use **From** or **To** on state triggers to ignore attribute-only changes. No entity migration is needed. The CareLink blueprint starts a fresh status sequence after a device change and skips connection and suspension transitions while identification conflicts. It ignores alarms older than the previous device's last accepted report.
>
> A standalone Guardian now shows `unknown` for pump battery, pump range, pump communication, suspension and temporary target. With conflicting model information a valid explicit pump percentage still counts. Future and out-of-order reports give `unknown` for live battery, connection, suspension and target readings. A threshold alert can miss the first low reading after a gap. Nightscout uploads stay unchanged. Both Flex combinations still need field confirmation.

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
