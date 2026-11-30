# WLED Hyperion Bridge

> ⚠️ **Beta / pre-release:** this branch is a test build for the new `external` realtime mode. Do not install it unless you are testing. Use the stable release for normal use, and back up Home Assistant before installing.

[![GitHub release](https://img.shields.io/github/v/release/Andres-3DArtist/wled_hyperion_bridge)](https://github.com/Andres-3DArtist/wled_hyperion_bridge/releases/latest)
[![HACS Custom](https://img.shields.io/badge/HACS-Custom-41BDF5.svg)](https://github.com/hacs/integration)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Tests](https://github.com/Andres-3DArtist/wled_hyperion_bridge/actions/workflows/ci.yml/badge.svg)](https://github.com/Andres-3DArtist/wled_hyperion_bridge/actions/workflows/ci.yml)

Home Assistant custom integration for controlling WLED realtime DDP input used by Hyperion.

The integration creates one bridge per Home Assistant area/zone. Each bridge exposes two controls:

```text
switch.<bridge_name>_hyperion_sync
select.<bridge_name>_source
```

A bridge contains a named list of WLED devices and a list of Hyperion realtime sources.

- **Switch ON** selects the primary source.
- **Switch OFF** selects the secondary source if one exists, otherwise Free.
- **Select** is the full control: `Free` plus every configured source.

Only one source is enabled at a time; the others are muted. When leaving `Free` for a source, the integration snapshots the current WLED state. Switching between sources keeps that snapshot. Returning to `Free` disables every managed source, restores the snapshot and leaves WLED usable from its app, effects and colors.

Polling is tolerant to partial failures: the bridge stays available while at least one WLED responds, and unreachable devices are listed in the `unreachable` switch attribute.

## Compatibility

- Home Assistant 2025.1.0+
- WLED 0.16.x
- ESP32 WLED devices, including Gledopto ESP32 controllers
- Hyperion configured with WLED/DDP output (optional output control needs the Hyperion JSON server)

## WLED API Behavior

This integration uses the documented WLED JSON state API:

- `GET /json/state`
- `POST /json/state`

Relevant WLED fields:

- `lor`: live data override. `0` disables override and allows realtime input. `2` keeps realtime override active until reboot.
- `live`: realtime mode. Posting `false` exits realtime mode.
- `bri`, `seg`, `ps`, `pl`, `nl`, and related state keys are captured and restored per WLED device.

## Installation With HACS

1. Add this repository as a custom repository in HACS.
2. Select category `Integration`.
3. Install `WLED Hyperion Bridge`.
4. Restart Home Assistant.
5. Go to **Settings > Devices & services > Add integration**.
6. Search for **WLED Hyperion Bridge**.

## Configuration

First setup:

1. Enter a custom bridge name.
2. Choose the Home Assistant area for the bridge.
3. Optionally add the first Hyperion source (leave the host empty to skip).
4. Add the first WLED device to the bridge.

Later, when you add the integration again, the flow asks whether to create another bridge or add a WLED to an existing bridge.

For each WLED device, enter:

- Host or IP address
- HTTP port, usually `80`
- Optional WLED device name

Manage the bridge later from **Settings > Devices & services > WLED Hyperion Bridge > Configure**:

- add or remove WLED devices;
- add, remove or rename realtime sources;
- configure Free mode.

The bridge attributes include `wled_devices`, `unreachable`, `active_source`, `mode`, `sources`, `free_lock`, `source_error` and `snapshot_saved`. `hyperion` and `external_hyperion` remain as aliases for the first and second source.

## Realtime Sources

A source is a Hyperion JSON endpoint that can drive the bridge's WLED devices. Add one from **Configure > Add realtime source**:

- **Name**: shown in the source dropdown and dashboards, for example `RPi` or `PC`.
- **Host**: IP or hostname.
- **Port**: Hyperion JSON server, default `19444` (not the `8090` web UI port).
- **Token**: only if Hyperion API authentication is enabled.
- **Instance**: default `0`, or all instances.

The first source is the one selected by **switch ON**. The second source is selected by **switch OFF**. Every source appears in the `select` dropdown. Sources can be added while their host is off; the integration retries at runtime.

- The integration reads the LED output state first and only changes it when needed.
- A configured but stopped Hyperion instance is started automatically.
- Polling reconciles all sources and reopens WLED (`lor=0`) only when the selected source is ready.
- If the selected source cannot be enabled, the previous source is restored where possible and the error appears in `source_error`.
- Existing installs are migrated automatically: the old managed Hyperion becomes the first source and the old external endpoint becomes the second.

## Free Mode

Select **Free** in the source dropdown to use WLED normally, without Hyperion:

1. Every managed source is disabled.
2. The WLED state saved when a source was selected is restored.
3. WLED is left open (`lor=0`) so its app, effects and colors work.

Enable **Configure > Free mode settings > Lock WLED realtime in Free** if WLED should ignore realtime data while Free (`lor=2`). WLED colors and effects still work over HTTP.

The snapshot is taken when leaving Free and kept while switching between sources. Returning to Free restores it.

## Dashboard

The source selector is a normal Home Assistant `select` entity, so any card or automation can use it. Bubble Card example:

```yaml
type: custom:bubble-card
card_type: select
name: Fuente TV
entity: select.salon_source
icon: mdi:video-input-hdmi
state_content: state
```

Or from an automation:

```yaml
action: select.select_option
target:
  entity_id: select.salon_source
data:
  option: Free
```

The legacy switch still works: ON selects the first source, OFF selects the second source or Free if only one exists.

## Limitations

- The integration can only mute endpoints it can reach. Allow the Hyperion JSON API on port `19444` through the firewall and use the same token as in Hyperion.
- Only one managed source is enabled at a time. Unmanaged senders can still stream while Free is selected.
- Hyperion LED output is per instance. If several bridges share one instance, disabling one affects all of them.
- If a Hyperion server restarts, it may re-enable its output; polling re-asserts the selected source on the next cycle.

Brand assets are included at `custom_components/wled_hyperion_bridge/brand/icon.png` for Home Assistant 2026.3+ and HACS.

## Development

Run tests:

```bash
pytest
```

## Security

See [SECURITY.md](SECURITY.md) for how to report vulnerabilities.

## License

MIT — see [LICENSE](LICENSE). Copyright (c) 2026 Andres-3DArtist.

## Notes

WLED must be configured to receive realtime DDP packets on the network. This integration controls WLED's documented live override behavior through the JSON state API; it does not edit WLED network configuration.
