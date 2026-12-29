# CareLink for Home Assistant

The **Carelink Integration** shows glucose readings, trends and pump data in Home Assistant. Every update requires an internet connection to the [Medtronic CareLink](https://carelink.minimed.eu) cloud.

You can also upload readings and treatments to Nightscout. The **Local network** label in the Marketplace applies only to these optional uploads when you host Nightscout on your network.

<!-- ha-marketplace:exclude-start -->

[Installation](#installation) · [Docker and Python](#other-ways-to-get-login-data) · [Nightscout](#nightscout) · [Supported devices](#supported-devices) · [Connection alerts](#connection-alerts) · [Battery triggers](#battery-triggers) · [Dashboard card](#dashboard-card)

<!-- ha-marketplace:exclude-end -->

**Enjoying the integration?** You can [star this repository on GitHub](https://github.com/yo-han/Home-Assistant-Carelink) for free or donate using the buttons below.

[![Buy Me a Coffee](https://img.shields.io/badge/Buy_Me_a_Coffee-FFDD00?style=for-the-badge&logo=buymeacoffee&logoColor=000000)](https://buymeacoffee.com/yohangithub)
[![GitHub Sponsors](https://img.shields.io/badge/GitHub_Sponsors-24292F?style=for-the-badge&logo=githubsponsors&logoColor=EA4AAA)](https://github.com/sponsors/yo-han)

## Installation

**Requires Home Assistant 2024.12.0 or later.** Earlier releases of this integration advertised 2023.1.0, but Home Assistant versions before 2024.12 lack the blood glucose sensor class used by CareLink. If you run an older version, update Home Assistant before installing this release. Before upgrading, check the [person selection](#confirm-a-link-after-upgrading), [existing entities](#upgrading-existing-carelink-entries) and [Nightscout settings](#nightscout).

Install the **Carelink Integration** from **Settings → Marketplace**. On Home Assistant OS, the **Carelink Token Generator** is a separate app under **Settings → Apps** that creates your login file. Add the repository URL only in the app store.

**Already installed Carelink from the Marketplace?** Get your login data in step 1, then skip to step 3. You can close the setup form and reopen it later.

### 1. Get your CareLink login data

You'll need a CareLink account without MFA. For a MiniMed 7xxG pump, use a care partner account.

**Home Assistant Container** users can get login data with Docker or Python under **Other ways to get login data** below.

On **Home Assistant OS**, sign in as an administrator and add the app repository.

[![Add the Carelink Token Generator app repository to Home Assistant](https://my.home-assistant.io/badges/supervisor_add_addon_repository.svg)](https://my.home-assistant.io/redirect/supervisor_add_addon_repository/?repository_url=https%3A%2F%2Fgithub.com%2Fyo-han%2FHome-Assistant-Carelink)

To add it manually, go to **Settings → Apps → Install app → ⋮ → Repositories → Add**. Paste the following URL and select **Add**.

```text
https://github.com/yo-han/Home-Assistant-Carelink
```

1. Back in the app store, search for **Carelink Token Generator** and select **Install**.
2. On **Configuration**, set **Region** to `eu` or `us` and save. On **Info**, select **Start** and then **Open Web UI**.
3. On your local network, select **Start Login Process** → **Open Browser Window**. Sign in to CareLink and complete any CAPTCHA.
4. Wait for **Login successful!** The app saves `carelink_logindata.json` in your Home Assistant configuration folder. You can now stop the app.

### 2. Install the integration

<!-- ha-marketplace:exclude-start -->

[![Open Carelink Integration in the Home Assistant Marketplace](https://my.home-assistant.io/badges/marketplace_repository.svg)](https://my.home-assistant.io/redirect/marketplace_repository/?owner=yo-han&repository=Home-Assistant-Carelink&category=integration)

Home Assistant 2026.11 and later include the [Marketplace](https://www.home-assistant.io/integrations/marketplace/). You no longer need HACS.

To find the integration manually, open **Settings → Marketplace** as an administrator. On first use, read and accept the warning. Search for `Carelink` and open **Carelink Integration** by **yo-han**.

<!-- ha-marketplace:exclude-end -->

Select **Install**, check the version and confirm with **Install**. Setup usually opens automatically. Restart Home Assistant if prompted.

<!-- ha-marketplace:exclude-start -->

**Manual installation**

Copy the `custom_components/carelink` folder from the [latest release](https://github.com/yo-han/Home-Assistant-Carelink/releases/latest) into `custom_components` in your Home Assistant configuration folder. Restart Home Assistant and continue below.

<!-- ha-marketplace:exclude-end -->

### 3. Finish setup

If the setup form is closed, go to **Settings → Devices & services → Add integration** and search for `Carelink`, or use this button.

[![Start Carelink setup in Home Assistant](https://my.home-assistant.io/badges/config_flow_start.svg)](https://my.home-assistant.io/redirect/config_flow_start/?domain=carelink)

Choose one sign-in method.

- **Use the Token Generator file** to read `/config/carelink_logindata.json`. If the file is missing or invalid, generate or replace it and submit the same step again. If Home Assistant finds the older `custom_components/carelink/logindata.json` file, you can select it explicitly instead.
- **Upload logindata.json** to select a JSON file from your device (up to 64 KiB). Home Assistant removes the temporary upload after reading it. Keep the original file private.
- **Enter login data manually** to copy `access_token`, `refresh_token` and `client_id` from the same file. Include `client_secret` and `mag-identifier` if present.

Care partners with several active links choose the first person to follow by CareLink username. You can [add more people](#follow-several-people) after setup. A new entry with a single active link saves that choice automatically. If there are no active links, activate one in CareLink and try again. A patient account skips this step.

After CareLink verifies your login, choose how often to check for readings (30–300 seconds, default 60) and when to [flag delayed readings](#highlight-delayed-readings) (1–1440 minutes, default 15).

**Nightscout uploads are off by default.** To enable uploads, select **Upload to Nightscout** and enter both the URL and the API secret on the next screen. Submit to finish setup.

To change these settings, go to **Settings → Devices & services → Carelink → ⋮ → Reconfigure**. Leave both Nightscout fields blank to keep an existing connection, or provide both values to replace it. Turn off uploads to remove the saved URL and secret.

### Follow several people

Use the existing care partner entry for everyone linked to the same account. Open **Settings → Devices & services → Carelink → ⋮ → Reconfigure**.

- **Add a person** shows the active links you have yet to select. Choose a username. Nightscout starts off for each new person. To upload, enter that person’s server URL and API secret. Check the destination carefully before saving.
- **Change settings** lets you select whose Nightscout connection to change or disable. The scan interval and delay threshold apply to everyone on this account.
- **Remove a person** removes that person’s device, entities, selection, upload settings and local upload tracking. Check any automations that used those entities. The other people keep their settings and history. To stop following the last person, remove the entry. These actions leave your CareLink links and Home Assistant’s history retention settings unchanged.

Your original device keeps its IDs. Additional devices have permanent local numbers such as **CareLink 2**. Match the numbers to the active usernames in **Change settings**. Use sensors from one device in each automation. A missing link pauses only that person’s readings and uploads. Restore the link in CareLink to resume automatically.

All supported Home Assistant versions use a single configuration entry per account. It owns the devices and renews the login for everyone. [Config subentries](https://contributors.home-assistant.io/core/integrations/subentries/) are unavailable on Core 2024.12, so **Reconfigure** manages the selections on both older and newer versions.

### Restore access from Repairs

If CareLink rejects the saved login, open **Settings → System → Repairs** and select the affected CareLink entry. Generate new login data for the same account. Recheck the Token Generator file, upload the replacement or enter its values manually. If an older entry asks whom to follow, confirm the person previously monitored.

Home Assistant verifies the account and at least one selected active link before replacing a care partner’s login. It then resumes updates with the same entities, history, polling and Nightscout settings. If you cancel, the original entry stays in place. Reload it to start the repair again. Temporary service failures retry automatically.

### Confirm a link after upgrading

**If your old care partner entry had no saved username, readings and Nightscout uploads pause until you confirm whom to follow.** Even a single remaining link could belong to someone else. An existing explicit choice stays in place.

1. Open **Settings → Devices & services → Carelink → ⋮ → Reconfigure** on the existing entry.
2. Select the person whose readings belong in this entry’s history. If the person is missing, cancel and restore their link in CareLink first.
3. Review the polling and Nightscout settings. Keep uploads enabled only if the saved server belongs to this person. Finish the setup to resume updates with the same entities and history.

Before each poll the integration checks that the saved link is active. If it disappears or cannot be verified, updates and uploads pause. Restore the original link in CareLink. Home Assistant retries automatically and clears the repair when the link works again.

**After upgrading**, check that the readings belong to the intended person before resuming automations or uploads. If CareLink cannot verify the person, the integration skips the update and the upload. Check the original account and link in CareLink. Updates resume automatically when the next valid response arrives.

### Upgrading existing CareLink entries

Make a Home Assistant backup before updating. Keep your existing CareLink entries. If you have several, pause their automations until you have checked the sources after the update.

Home Assistant now identifies each sensor by its configuration entry and sensor key. When the saved entry and device match, the update changes only the internal unique ID. Entity IDs, custom names, disabled settings, history and references in dashboards and automations stay in place. An entry that previously had missing sensors gets its own set. New devices belong to a single configuration even if the phone identifier is missing or shared.

After restarting, open **Settings → Devices & services → Carelink**. Check each device against the intended CareLink account and verify the entities selected on your dashboards and in your automations. An earlier collision may already have changed which device an entity belonged to. The update cannot reconstruct that earlier assignment or separate past readings.

- If Home Assistant is waiting for device information, let it retry after CareLink reports the device again.
- If the log says some legacy entities could not be matched safely, their old IDs stay in the registry and may show as unavailable. Check the live entities on the correct device and select those in affected cards and automations before enabling them again.
- If setup reports conflicting entity ownership, that entry stays unloaded. Keep affected automations paused. Restore a known good backup or ask for help with the error text only. Avoid editing registry files or sharing login data.

### Other ways to get login data

Use either method on a computer you trust. Keep the resulting `logindata.json` private. Install the integration in step 2 if needed, then upload the file or enter its values manually in step 3. To use the Token Generator file option instead, copy it into your Home Assistant configuration folder as `carelink_logindata.json`.

#### Docker

From the root of a fresh copy of this repository, create the settings file.

```bash
cd token-tool
cp .env.example .env
```

For a US account, set `CARELINK_REGION=us` in `.env`. Then start the tool.

```bash
docker compose up --build
```

Open [the login window](http://localhost:6080/vnc.html?autoconnect=true), sign in and complete any CAPTCHA. The file is in `token-tool/output/logindata.json`. See the [Docker tool guide](https://github.com/yo-han/Home-Assistant-Carelink/blob/develop/token-tool/README.md) for troubleshooting.

#### Python (existing setups)

If you already have Firefox and a working environment for the [Python login script](https://github.com/yo-han/Home-Assistant-Carelink/blob/develop/utils/carelink_carepartner_api_login.py), run it from its folder. Add `--us` for a US account. For a new setup, use the app or Docker, as the script relies on older versions of its dependencies.

```bash
python carelink_carepartner_api_login.py
```

Sign in to CareLink in Firefox and complete any CAPTCHA. The script writes `logindata.json` in the current folder.

### How the integration manages login data

The integration saves the login fields needed for automatic renewal in `/config/carelink_logindata_<entry_id>.json`. A new upload or manual setup uses only the credentials you supplied. The Token Generator option and older installations can still pick up a newer shared file for the same account.

For new selections, the entry stores a fingerprint of each chosen CareLink username. It does not keep a copy of the list of linked people. Removing the integration entry removes its private login file, selections, Nightscout settings and local upload tracking data. The original shared and legacy files remain yours to manage.

## Nightscout

**Upgrading a Nightscout dashboard or alert?** Switch from `pump.battery.voltage` to `pump.battery.percent`. Earlier uploads used the phone's charge as a voltage. New uploads include only the pump's valid battery percentage. Past records stay unchanged.

Review the [Nightscout percentage thresholds](https://nightscout.github.io/nightscout/setup_variables/#pump-pump-monitoring) `PUMP_WARN_BATT_P` and `PUMP_URGENT_BATT_P`. CareLink sends a reported 0%, but [some versions of the pump plugin](https://github.com/nightscout/cgm-remote-monitor/blob/c6a0d8ed65637bc90d3090e6e7a0f752041c57fd/lib/plugins/pump.js#L321-L327) can skip the display and alert at 0%.

**Nightscout glucose uploads** skip readings without a valid sensor state, numeric glucose value or measurement time. You may see gaps during warm-up or a sensor change. This check requires no configuration and leaves existing Nightscout records unchanged.

**Check automations and Nightscout dashboards after upgrading.** For all pump models, Home Assistant now shows the glucose trend as `unknown` when there is no usable glucose sample. Missing or invalid pump values can also show as `unknown` and be omitted from Nightscout. A single valid model code is enough for device status. When the [model is unclear](#how-home-assistant-identifies-a-pump), Nightscout skips device status and still receives valid glucose entries. Status uploads resume when the model is clear again.

The optional uploader requires **Nightscout 14.2.0 or later**. If you run an older version, upgrade Nightscout before updating this integration.

Enter your Nightscout URL and API secret. For a new or replacement destination, use the direct server URL without embedded credentials, query parameters or fragments. To keep an existing connection, leave both fields blank when reconfiguring. The uploader computes the SHA-512 hash for the `API-SECRET` header.

**Before upgrading**, check your configured URL under **Settings → Devices & services → Carelink → Reconfigure**.

- If the stored path contains capital letters, **uploads pause on upgrade**. CareLink readings continue. Older versions used the lowercase path. Check the exact address on your server. To resume, choose **Reconfigure**, keep uploads enabled and enter both the final URL and API secret. Leaving the fields blank cannot confirm a paused destination. Turning uploads off removes both settings.
- A saved URL with mixed-case embedded credentials can also require confirmation. Use a direct URL without embedded credentials when reconfiguring. Check **Settings → System → Repairs** for the prompt.
- If the URL redirects to a different host, scheme or port, enter the final address directly. Uploads stop at a change of destination. Configurations that have only ever followed one person still allow redirects within the same scheme, host and port.
- Before adding a second person, set a direct server URL for each person. From then on, CareLink blocks all Nightscout redirects, even to a different path on the same host. This still applies if you later remove everyone except one person.
- A direct URL without embedded credentials and with a lowercase path needs no change.

The Nightscout uploader sends valid glucose readings and can add treatments with the amount of carbs and insulin.
Nightscout's `pump` plugin shows the insulin remaining in the reservoir. The `iob` plugin shows the active insulin reported by the pump. Enable both plugins in Nightscout and set `DEVICESTATUS_ADVANCED=true` to see both values.

### Uploaded data

- DeviceStatus
- Glucose entries
- The newest valid glucose entry uses CareLink's `lastSGTrend`, mapped to Nightscout's direction values. Older entries retain calculated directions using timestamp-ordered readings; unsupported CareLink values are sent as `NOT COMPUTABLE` and logged.
- Basal
- Bolus
- AutoBolus
- Alarms
- Alerts
- Messages

### Refresh and upload status

Home Assistant adds two diagnostic sensors to each entry after the first successful CareLink refresh. Find them in the **Entities** list for the Carelink integration.

- **CareLink refresh** reports `success` or `failure` for the latest poll. Use **Reading delayed** to check the age of the measurement.
- **Nightscout upload** keeps the last upload result if a CareLink outage prevents the next attempt.

| Nightscout state for automations | Meaning |
| --- | --- |
| `disabled` | Uploads are turned off or paused pending confirmation of the destination. Check **Settings &rarr; System &rarr; Repairs**. |
| `not_run` | No upload has run yet. Both operations start at `not_run` when uploads are enabled. |
| `no_new_records` | Nightscout accepted device status. There were no new readings or treatments to send. |
| `success` | Nightscout accepted new records and all other uploads succeeded. |
| `partial_failure` | Nightscout accepted some data, but another record or category failed. |
| `failure` | The upload failed without a confirmed success. |

The integration retries failed records on the next poll if CareLink still supplies them. The diagnostic sensors make no extra requests. Your Home Assistant history and automation trace settings determine how long the states are kept.

## Supported devices

- [Medtronic Guardian Connect CGM](https://hcp.medtronic-diabetes.com.au/guardian-connect) (*to be confirmed*)
- [Medtronic MiniMed 770G pump](https://www.medtronicdiabetes.com/products/minimed-770g-insulin-pump-system) — [**Simulation only. No physical 770G test yet.**](#checking-minimed-770g-updates)
- [Medtronic MiniMed 780G pump](https://www.medtronic-diabetes.co.uk/insulin-pump-therapy/minimed-780g-system) (unconfirmed pairings with [Simplera Sync](#minimed-780g-with-simplera-sync) and [Instinct](#minimed-780g-with-instinct-by-abbott))

### MiniMed 780G with Simplera Sync

**Home Assistant compatibility remains unconfirmed.** [MiniMed describes Simplera Sync](https://www.minimed.com/en-us/loop-blog/meet-simplera-sync-sensor) as a disposable sensor without a separate rechargeable transmitter. The earlier [standalone Simplera report](https://github.com/yo-han/Home-Assistant-Carelink/issues/115) covered a different setup.

[Simulated CareLink replies](tests/test_simplera_sync.py) let us check how Home Assistant and a mock Nightscout server handle the following cases.

| Scenario | Result in the simulation |
| --- | --- |
| Active readings and resumption after a sensor change | Measurement time, glucose in mg/dL and mmol/L, and trend updated together. |
| Warm-up or unknown sensor state | No new glucose reading. An earlier valid reading kept its original time. With no valid reading, glucose and measurement time showed `unknown`. |
| Text and legacy numeric alarm codes | Home Assistant signalled each active alarm once. Nightscout received one note when the alarm cleared. |
| Transmitter battery | The disposable sensor had no percentage and triggered no low-battery action. A rechargeable transmitter on the same simulated pump reported a percentage and triggered the action. |

A comparison with CareLink Connect on a paired 780G is still needed. For [#233](https://github.com/yo-han/Home-Assistant-Carelink/issues/233), compare consecutive readings in both apps. Report only whether the measurement times advanced and whether glucose, units and trend matched. Keep readings, times, screenshots, identifiers and login files private.

### MiniMed 780G with Instinct by Abbott

**Home Assistant compatibility remains unconfirmed.** [MiniMed lists Instinct by Abbott](https://www.minimed.com/en-us/products/minimed-780g-insulin-pump-system) for the US 780G. The HTTP 206 report in [#117](https://github.com/yo-han/Home-Assistant-Carelink/issues/117) predates the [updated request format](https://github.com/yo-han/Home-Assistant-Carelink/pull/161). We still need a comparison with a linked US care partner account using the current integration.

[Simulated US responses](tests/test_instinct.py) show how to distinguish three cases.

- **Failed refresh.** HTTP 206 made the reading unavailable. Polling resumed automatically when valid data returned. A missing account link caused a separate failure with a Home Assistant repair.
- **Empty report.** With an empty patient record, **CareLink refresh** showed `success` and **Last glucose update** showed `unknown`. **Nightscout upload** showed `failure` because there was no device status to send.
- **Stale reading.** **Last connection update** advanced while **Last glucose update** stayed the same. **Reading delayed** cleared when a fresh measurement arrived, even with the same glucose value.

Both simulated 780G configurations produced two consecutive glucose updates in mg/dL and mmol/L with the expected trend. Both reported pump and phone battery levels. Only the rechargeable configuration reported a transmitter battery level. The disposable format is an assumption until a real Instinct pairing is checked.

For [#234](https://github.com/yo-han/Home-Assistant-Carelink/issues/234), compare three consecutive readings for the same person in CareLink Connect and Home Assistant. Report only whether both updates advanced and whether glucose, units and trend agreed, or which case above you saw. Keep readings, times, account details, screenshots, logs and login files private.

### Switching from a 780G to a MiniMed Flex

**Home Assistant compatibility remains unconfirmed for both pairings.** MiniMed documents [sharing via CareLink Connect](https://www.minimed.com/nl-nl/producten/minimed-flex-system) and identifies the Flex pump as [MMT-8062](https://www.minimed.com/content/dam/documents/user-guides/us/en-us/minimed-flex-user-guide.pdf.coredownload.inline.pdf#page=10). We have no live comparison for either region.

| Region and sensor | What we tested | Still needed |
| --- | --- | --- |
| [Europe with Simplera Sync](https://news.minimed.com/2026-11-17-MiniMed-Launches-MiniMed-Flex-TM-%2C-its-Smallest-and-Most-Discrete-Insulin-Pump%2C-in-Europe) | Simulated Dutch care partner account | Compare three consecutive measurements locally |
| [US with Instinct by Abbott](https://news.minimed.com/2026-08-17-MiniMeds-Smallest-App-Controlled-Insulin-Pump-Now-Shipping-with-the-Worlds-Smallest-Sensor) | Simulated US care partner account | Repeat the comparison independently |

[The tests](tests/test_flex.py) assume both sensors use the existing CareLink data format. Home Assistant showed the expected measurement times, glucose in both units, trend, reservoir units, active insulin and suspension. A newer phone connection left an old glucose sample [delayed](#highlight-delayed-readings). The tests also checked uploads to a mock Nightscout server. See [battery triggers](#battery-triggers) for the limits of each battery reading.

**Keep the existing CareLink entry** if you follow the same person. In the simulation, entity IDs, device assignments for both people and settings survived the switch and a reload. Check the linked person, the Nightscout destination if enabled, and **Last glucose update** before relying on existing automations. **Last connection update** alone cannot confirm a new measurement.

For [#235](https://github.com/yo-han/Home-Assistant-Carelink/issues/235), report only the region and sensor, whether the measurement time advanced twice in both apps and which fields matched, differed or could not be checked. Keep values, times, identifiers, screenshots, logs and login files private.

### Checking MiniMed 770G updates

**We have not tested this integration with a physical MiniMed 770G.** Compatibility remains unconfirmed. The [Home Assistant tests](tests/test_770g.py) use simulated CareLink responses for [six 770G model codes](https://www.medtronicdiabetes.com/res/img/pdfs/US-IPT-2200027-Zero-Basal-Unit-US-Patient-Letter.pdf#page=1) and a 780G (MMT-1884) for comparison.

Both the [770G](https://origin.medtronicdiabetes.com/minimed-770g-system-support/minimed-mobile-app-training) and [780G](https://www.minimed.com/en-us/support/product-support/780g/minimed-mobile-app) use MiniMed Mobile to sync with CareLink. In our European and US simulations, both models showed the latest valid glucose measurement, trend, pump suspension and pump battery percentage. Phone and transmitter battery levels stayed `unknown` on the 770G. The [780G battery checks](#battery-triggers) recognised both percentages in the simulated rechargeable transmitter setup.

**If updates appear to stop**, compare **Last glucose update** with **Last connection update**. The phone can reconnect while glucose data is still [delayed](#highlight-delayed-readings). A late measurement can trigger **New reading**. Only a newer, fresh measurement also triggers **Readings resumed**.

To check a linked 770G with CareLink Connect and Home Assistant, use the same person and glucose unit in both apps.

1. Compare the latest individual glucose reading and its measurement time with **Glucose** and **Last glucose update** in Home Assistant. The [CareLink Connect home screen](https://www.minimed.com/en-us/support/product-support/780g/carelink-connect-app) shows when data was uploaded. If you can only see the upload time, mark the measurement time as **not checked**.
2. Repeat for two more measurements after Home Assistant polls. Check that the measurement time advances in both apps, even when the value stays the same.
3. For each field you can see in both apps, check whether glucose, trend, pump suspension and pump battery agree. Mark anything you cannot compare as **not checked**.

In [#232](https://github.com/yo-han/Home-Assistant-Carelink/issues/232), report only whether measurement times advanced on both updates and whether each field matched, differed or could not be checked. Keep readings, times, identifiers, screenshots, logs and login files private.

### How Home Assistant identifies a pump

The device page, **Model number** sensor and [battery triggers](#battery-triggers) use the same model from each successful CareLink update. A pump replacement updates the existing device for that person. Entity IDs and history stay together.

| What CareLink reports | What Home Assistant uses |
| --- | --- |
| Only `medicalDeviceInformation.modelNumber` or only the older `pumpModelNumber` | The single code. |
| Both fields with exactly the same code | The shared code. Neither field takes priority. |
| Different codes, no code, or a malformed field (including an explicit `null`) | The device has no model, **Model number** shows `unknown`, and phone and transmitter battery triggers are inactive. |
| A valid but unrecognised code | The reported code is visible. Model-specific battery triggers stay inactive. |

Valid glucose remains available in all four cases. Pump percentages stay visible unless CareLink clearly identifies a [standalone sensor](#feature-support-per-person). Check automations that use **Model number** or the two optional battery triggers after upgrading.

The [battery evidence below](#battery-triggers) includes public reports for Guardian 4 and a mapping of 12 MiniMed 780G codes. [Automated tests](tests/test_entities.py) cover all 12 with synthetic data, including the rechargeable transmitter format (`DURABLE`). Physical testing of every combination is still outstanding. See the [MiniMed Flex test results and limitations](#switching-from-a-780g-to-a-minimed-flex).

![CareLink sensors in Home Assistant](https://github.com/yo-han/Home-Assistant-Carelink/blob/develop/carelink-integration-preview.png?raw=true)

### Feature support per person

Open **Developer tools → States** and find the **Model number** sensor for the person you want to check. Its `feature_support` attribute lists each feature separately, even when the model is unknown. A feature can be `supported` while its current value is `unknown`. Use the reading itself to decide whether you have a current value.

| Feature key | Evidence for `supported` |
| --- | --- |
| `pump_battery_level` | An explicit [pump percentage](#battery-triggers), including zero. |
| `conduit_battery_status` | The current report identifies an NGP pump with a known 780G code. |
| `sensor_battery_level` | The same 780G evidence plus a `DURABLE` transmitter. |
| `binary_sensor_conduit_in_range`, `binary_sensor_conduit_pump_in_range`, `binary_sensor_conduit_sensor_in_range` | Each needs its own boolean range flag. |
| `binary_sensor_pump_comm_state`, `binary_sensor_sensor_comm_state`, `pump_suspended` | Each needs its own boolean communication or suspension flag. Both true and false count. |
| `temp_target` | A [banner list](#temporary-target-exercise-mode) that establishes an active or inactive target. |
| `last_alarm` | A recent alarm timestamp. |
| `active_notification` | A recent alarm with an occurrence ID and enough clearance history to determine its status. |

`unsupported` applies to the separate transmitter battery with a `DISPOSABLE` sensor. It also applies to pump battery, pump range, pump communication, suspension and temporary target when CareLink identifies a [standalone Guardian](https://github.com/nightscout/minimed-connect-to-nightscout/blob/57bb042c4342834129ae49bded42cb354ca3bf45/transform.js#L87-L106) (`medicalDeviceFamily` is `GUARDIAN` and neither model field names a pump). Those readings show `unknown`. If the family is missing or conflicts with a pump model, explicit pump readings still count.

`undetermined` means there is too little evidence. For example, a missing alarm tells you nothing about whether the device can report alarms. CareLink remembers observed features in memory for each linked person until a device change, conflicting identification or reload. Phone and transmitter batteries always require current evidence. Both Flex combinations remain [unconfirmed in practice](https://github.com/yo-han/Home-Assistant-Carelink/issues/238).

For a template, replace the example entity ID with your own. The fallback covers missing attributes, including during an outage.

```jinja
{{ (state_attr('sensor.example_model_number', 'feature_support') or {}).get('pump_suspended', 'undetermined') }}
```

**Check automations after upgrading.** Reports from the future or older than the last accepted report give `unknown` for live battery, connection, suspension and target readings. Missing or stale timestamps still make these readings `unavailable`. State triggers without a **From** or **To** filter can also run on attribute changes. The feature list stays out of Recorder history. Entity IDs, polling and Nightscout uploads stay the same.

### Temporary service interruptions

Home Assistant automatically retries after a CareLink outage. If CareLink replies with HTTP 429 or 503 and a valid `Retry-After` delay or HTTP date within the next 24 hours, Home Assistant can use it for the next poll. This requires Home Assistant 2025.12 or later for normal polling and 2026.11 or later for the first refresh during setup. Earlier versions and responses without a usable delay follow the normal retry schedule. Successful updates return to your configured interval. A delay on early sign-in renewal postpones only that renewal while the existing session is still valid. If the session expires or CareLink rejects it, updates wait for renewal.

### Connection alerts

Five binary sensors report whether the pump and glucose sensor are communicating and whether the conduit, pump and sensor are in range.

| State | Meaning |
| --- | --- |
| `on` | CareLink reports a connection or a device within range. |
| `off` | CareLink explicitly reports a disconnection or a device out of range. |
| `unknown` | The field was missing, invalid or [unsupported](#feature-support-per-person), or the report was out of order or in the future. |
| `unavailable` | The update failed, the connection timestamp is missing or the connection data is at least two hours old. |

**Upgrading an automation?** Earlier versions reported missing values as `off`. For confirmed disconnections, use a [State changed trigger](https://www.home-assistant.io/triggers/state/) with `to: "off"`. Leave **From** empty to catch a disconnection after an `unknown` state. A trigger with `from: "on"` would miss that transition. If you also want alerts about missing data, add a separate trigger for `unknown` or `unavailable`.

### Pump suspension

**Pump suspended** is a read-only binary sensor. It works with Nightscout disabled. It shows `on` when CareLink reports `pumpSuspended: true` and `off` for `false`. A missing or unrecognised value, a standalone sensor or an out-of-order or future report gives `unknown`. A failed poll, a missing connection timestamp or connection data at least two hours old gives `unavailable`. **Last low glucose suspended marker** remains a separate historical event.

The sensor updates on the next successful poll (every 60 seconds by default), plus any delay before CareLink receives the change. It cannot control the pump. Your Home Assistant Recorder settings determine whether and how long the state is kept.

### Battery triggers

**Check pump battery automations after upgrading.** For every pump model, **Pump battery level** uses only a numeric `pumpBatteryLevelPercent` from 0 to 100 inclusive. Zero is a valid reading. Missing values, text (including `"20"`), booleans and out-of-range numbers now give `unknown`. Automations that treated a negative value as a low battery may stop firing. The entity ID stays the same.

In an automation, select a CareLink battery entity and choose [Battery level crossed threshold](https://www.home-assistant.io/triggers/battery.level_crossed_threshold/). On Home Assistant Core 2026.12.3 and 2026.12.4, **Below 20%** fired for a drop from 20% to 19% or 0%. A change from 20% through `unknown` to 19% did not fire. If you also want to know when data goes missing, add a separate state trigger for `unknown`.

Two more entities support this trigger when CareLink identifies a MiniMed 780G. The integration checks the `NGP` family and a [known 780G model number](https://github.com/paul1956/CareLink/blob/757b39bafbf734b89b44c1e6b2f8c51300852806/src/CareLink/Models/DeviceModelMap.vb#L105-L116) using the [model rules above](#how-home-assistant-identifies-a-pump). The family alone cannot identify the pump.

| Entity | What it measures | Evidence for the percentage |
| --- | --- | --- |
| Conduit battery level | The phone running MiniMed Mobile | [Pumpkin’s 780G data format](https://github.com/biscuitj/pumpkin/blob/cb43232f71526755af8af57cf2b7f0410b13d572/docs/DATA-SCHEMA.md#L40-L51) and [phone battery mapping](https://github.com/biscuitj/pumpkin/blob/cb43232f71526755af8af57cf2b7f0410b13d572/bridge/src/carelink-data.js#L308-L312) identify `conduitBatteryLevel` as a percentage. |
| Sensor battery level | The rechargeable transmitter, such as Guardian 4 | [Nocturne’s Guardian 4 report](https://github.com/nightscout/nocturne/issues/3578) identifies `gstBatteryLevel` as a percentage. The [CareLink desktop client](https://github.com/paul1956/CareLink/blob/757b39bafbf734b89b44c1e6b2f8c51300852806/src/CareLink/Helpers/Form1Helpers/Form1TransmitterBatteryHelper.vb#L9-L38) uses it for `cgmInfo.sensorType` equal to `DURABLE`. |

**Upgrading an existing installation?** All entity IDs stay the same. If the device or encoding is unconfirmed, the affected entity now shows `unknown` and has no percentage unit or battery trigger. This includes the transmitter battery on disposable sensors. The checks rely on public implementations and device reports. Other models may use different encodings.

A missing or invalid transmitter level, including [status codes such as −1 and 255](https://github.com/paul1956/CareLink/blob/757b39bafbf734b89b44c1e6b2f8c51300852806/src/CareLink/Helpers/Form1Helpers/Form1UpdateHelpers.vb#L603-L607), shows as `unknown`. An actual 0% reading stays at 0%.

**MiniMed Flex (MMT-8062).** The [Flex technical guide](https://www.minimed.com/content/dam/documents/en-us/minimed-flex-technical-guide.pdf#page=117) distinguishes remaining pump time from phone charge. A [desktop client](https://github.com/paul1956/CareLink/blob/757b39bafbf734b89b44c1e6b2f8c51300852806/src/CareLink/Forms/Form1.vb#L852-L861) uses `pumpBatteryLevelTime` as minutes for [Flex battery display](https://github.com/paul1956/CareLink/blob/757b39bafbf734b89b44c1e6b2f8c51300852806/src/CareLink/Forms/Form1.vb#L6871-L6880). CareLink for Home Assistant never estimates a pump percentage from time remaining, an icon, the phone or the transmitter.

[Flex tests](tests/test_flex.py) use simulated replies. For both European Simplera Sync and US Instinct, we still need [field confirmation](https://github.com/yo-han/Home-Assistant-Carelink/issues/236) of which battery fields CareLink supplies, their units and any missing-value codes. The phone and transmitter stay `unknown` without battery triggers. A rechargeable pump can be paired with a disposable sensor.

### Temporary target (exercise mode)

**Temporary target active** is a read-only binary sensor. It works with Nightscout disabled and adds no Nightscout uploads.

- `on` means CareLink reports a `TEMP_TARGET` banner in `pumpBannerState`. If CareLink supplies a duration, the `time_remaining` attribute estimates minutes left, rounded up. An active banner without a usable duration has no countdown.
- `off` means the current banner list is empty or contains only other recognised banners. Cancelling early takes effect on the next poll that reports the change.
- `unknown` applies to a standalone sensor or an out-of-order report. It also applies when the banner list is missing, incomplete or unrecognised, the report time is ambiguous or in the future, or the estimated end has passed without a new report.
- `unavailable` means the poll failed or the connection timestamp is missing or at least two hours old.

Each poll subtracts elapsed time since `lastConduitDateTime` in UTC. Repeated reports and restarts cannot reset the countdown. Home Assistant's history and automation trace settings determine retention.

The sensor adapts [@ultrasecreth's proposal in #158](https://github.com/yo-han/Home-Assistant-Carelink/pull/158). It interprets `timeRemaining` as minutes, following [Pumpkin's 780G mapping](https://github.com/biscuitj/pumpkin/blob/cb43232f71526755af8af57cf2b7f0410b13d572/bridge/src/carelink-data.js#L251-L253) and the [CareLink desktop client](https://github.com/paul1956/CareLink/blob/757b39bafbf734b89b44c1e6b2f8c51300852806/src/CareLink/Helpers/Form1Helpers/Form1UpdateHelpers.vb#L997-L1009).

## Automate status changes and notifications

Use the optional **CareLink status changes and notifications** blueprint with Home Assistant 2024.12 or later and a version of CareLink that includes the notification trigger.

1. Go to **Settings → Automations & scenes → Blueprints → Import blueprint**. Paste the [blueprint URL](https://github.com/yo-han/Home-Assistant-Carelink/blob/develop/blueprints/automation/carelink/alerts.yaml), select **Preview**, then **Import blueprint**.
2. Select a connection or range sensor, **Pump suspended** and **Active notification** from the same CareLink device. Mixing devices prevents the automation from running.
3. Add actions for any of the five changes and save. All actions start empty. For a local alert, add **Persistent notification: Create** under **Connection lost** and enter `{{ alert_message }}` as the message. The built-in text omits names, readings, identifiers and alarm details.

**Connection lost**, **Connection restored**, **Pump suspended** and **Pump resumed** require a direct change between `on` and `off`. Startup, reload and transitions through `unknown` or `unavailable` stay silent. A change of pump family, model or sensor type starts a new sequence. The blueprint skips status transitions while device information conflicts.

**New active notification** runs once for each distinct occurrence that CareLink confirms. A new occurrence of the same type counts. Clearing an alarm or receiving it again after a failed poll stays silent. The first fresh update after setup or reload sets a baseline. The integration ignores older responses, future timestamps and data at least two hours old. After a device change, an alarm older than the previous device's last accepted report stays visible in the alarm history without firing this action. The integration remembers the latest alarm in memory and leaves Home Assistant history and trace settings unchanged.

The blueprint uses normal polling (every 60 seconds by default). Changes appear after CareLink reports them and the next poll succeeds. Changes that start and end between polls can be missed.

### Pump alarm codes

**Check custom templates that match `messageId`.** The **Last alarm** and **Active notification** entities keep the original scalar code in `faultId`. A recognised integer such as `105` or the text `"105"` keeps its legacy message. The synthetic examples `105.5`, `"105.5"` and `"105.50"` now give `UNKNOWN` in Home Assistant and an `Unknown` note in Nightscout when the alarm clears. Earlier versions could show a reservoir message for a different code. Missing and malformed codes also give an unknown message. Descriptive Simplera messages still work.

If you want an alert for every new occurrence, use **New active notification** in the [blueprint above](#automate-status-changes-and-notifications). It works independently of the message text. To filter by a specific code, check the full `faultId` and avoid rounding or converting it to an integer.

**Nightscout upgrades.** CareLink checks the previous 25 hours of local upload fingerprints to avoid resending recognised notes. If two codes shared one old label and time, the unchanged label takes priority when both are present. Older fingerprints cannot always identify the original alarm. Different codes at the same time can now produce separate `Unknown` notes. The notes contain no new fields, and previously uploaded notes stay as they were.

The [reference client](https://github.com/paul1956/CareLink/blob/757b39bafbf734b89b44c1e6b2f8c51300852806/src/CareLink/SupportClasses/PersistentLookups.vb#L272-L289) treats decimal identifiers separately. The [tests](tests/test_alarm_codes.py) simulate a 780G and a switch to Flex. They establish no new Flex alarm meanings. This change builds on [DBrotkatze’s contribution in #244](https://github.com/yo-han/Home-Assistant-Carelink/pull/244).

## Dashboard card

Home Assistant groups readings under **Sensors**. Enable **Diagnostic** in the device section to also show connection details, battery levels and device information. The labels follow the Home Assistant system language. Existing entity IDs and custom names stay the same.

For [SugarTV Card](https://github.com/wiltodelta/homeassistant-sugartv-card), select **Glucose (mg/dL)** or **Glucose (mmol/L)**. The card finds **Glucose trend** and **Last glucose update** from the same device using their matching entity IDs. Select **Active insulin** for `insulin_value` to show it above the reading.

If you changed the IDs or Home Assistant added a number such as `_2` at the end, select the matching trend and reading time explicitly in the card editor. Use the same device for all fields.

![SugarTV Card in a wide and a tall dashboard slot](https://raw.githubusercontent.com/wiltodelta/homeassistant-sugartv-card/v0.17.1/sugartv-card-layouts.png)

### Highlight delayed readings

CareLink can stay connected while the same glucose reading keeps coming back. Put **Last glucose update** on your dashboard to see when the measurement was taken. **Last connection update** under **Diagnostic** shows when the connection last reported data.

The **Reading delayed** problem sensor turns on when the latest valid measurement is **at least 15 minutes old** by default. Change the threshold for each entry under **Settings → Devices & services → Carelink → ⋮ → Reconfigure**. Choose a whole number from 1 to 1440 minutes.

- `on` means the reading has reached or passed the threshold.
- `off` means the reading is fresh. A newer measurement counts even if the glucose value stays the same.
- `unknown` means the time is missing, invalid, in the future or ambiguous during a clock change.
- `unavailable` means the CareLink update failed. The next successful update checks the reading again.

The sensor checks the timestamp on each regular poll without making extra requests. With the default 60-second scan interval, a delay can take up to another minute to appear when polling succeeds. The existing two-hour rule for connection data stays the same.

To highlight a delay on your dashboard, add a [Home Assistant Alert card](https://www.home-assistant.io/dashboards/alert/). Replace the example entity ID with the ID of your **Reading delayed** sensor.

```yaml
type: alert
entity: binary_sensor.lab_example_reading_delayed
alert_color: amber
pulse: true
```

## Automate reading updates

The optional **CareLink reading updates** blueprint works with Home Assistant 2024.12 or later and the CareLink integration that includes the readings trigger.

1. Go to **Settings → Automations & scenes → Blueprints → Import blueprint**. Paste the [blueprint URL](https://github.com/yo-han/Home-Assistant-Carelink/blob/develop/blueprints/automation/carelink/readings.yaml), select **Preview**, then **Import blueprint**.
2. Open **CareLink reading updates**. Select **Last glucose update** and **Reading delayed** from the same device.
3. Choose any of the three actions and save. All three are empty by default. For example, under **Delay started**, add **Persistent notification: Create** with the message “Updates are delayed.” Under **Readings resumed**, use “Updates have resumed.” Leave **New reading** empty to receive only those two local notifications.

**New reading** runs once for each newer valid measurement time seen by the automation, even when the value stays the same. Duplicate and older readings are ignored. **Delay started** runs once per interruption. **Readings resumed** runs once on a newer, fresh reading, which can also trigger **New reading**. Missing data or a connection failure alone never signals recovery.

The first valid snapshot after startup or reload sets the baseline without running actions. If the delay is still active, the automation waits for recovery. It keeps this information in memory and leaves Recorder settings unchanged. It uses the normal CareLink poll, so detection may take up to one more scan interval (60 seconds by default) when polling succeeds. It makes no extra API requests.

## Download diagnostics

On Home Assistant 2026.5 or later, sign in as an administrator. Open **Settings → Devices & services → Carelink**, find the configuration you want to check and choose **⋮ → Download diagnostics**. Earlier supported releases can still use the integration and its status sensors.

Open the JSON file locally. Under `data`, look for the setup state, polling interval in seconds, CareLink refresh result and Nightscout upload result. For multiple people, `people` lists the separate results without names or identifiers. A failed refresh can coexist with a previous successful upload. The download uses current status and does not contact either service.

**Keep the file and filename private.** Home Assistant includes a local configuration ID in the filename. After startup, `setup_times` can contain the local IDs of all CareLink configurations. Home Assistant also adds system details, versions, public documentation links and Repairs, including ones from other CareLink configurations. Inspect the entire file locally. If you ask for help, copy only the necessary fields from `data`. Never attach the download, a login file or a raw CareLink response to an issue. CareLink does not send the file anywhere.

## Enable debug logging

The [logger](https://www.home-assistant.io/integrations/logger/) integration lets you define the level of logging activities in Home Assistant. Turning on debug mode will show more information about unsupported devices in your logbook.

```yaml
logger:
  default: critical
  logs:
    custom_components.carelink: debug
```

## Limitations

- CareLink MFA is not supported
- Notification messages are in English

## Requirements

- CareLink follower account (with MFA NOT ENABLED)
- Guardian Connect CGM outside US: patient or care partner account
- Guardian Connect CGM inside US: **not tested yet!** (possibly a care partner account)
- 7xxG pump outside US: care partner account (same as for Medtronic CareLink Connect app)
- 7xxG pump inside US: care partner account (same as for Medtronic CareLink Connect app)

## Credits

This integration builds on the [CareLink Python client](https://github.com/ondrej1024/carelink-python-client) by [@ondrej1024](https://github.com/ondrej1024) and the login script by Pal Marci (@palmarci).
