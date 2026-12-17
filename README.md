# WarmthPilot Heatpump Bridge

Home Assistant custom integration for the **WarmthPilot** heat-pump controller.
It reads the Midea climate entity and temperature sensors, reports snapshots to
the WarmthPilot Go service, executes the service's single allowed write
(`climate.set_temperature`), and provides a local safe-fallback watchdog when
the bridge connection or a core sensor fails.

This repository contains only the Home Assistant integration. The Go control
service and PWA are maintained separately from this repository.

[![Open your Home Assistant instance and open the repository inside HACS.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=zhang-hz&repository=WarmthPilot-HA&category=integration)

## Requirements

- Home Assistant **2024.11+** (tested with **2026.10.4**).
- A reachable WarmthPilot Go bridge endpoint, normally
  `http://100.x.y.z:8090` over Tailscale (or HTTPS).
- A Midea `climate` entity that supports `TARGET_TEMPERATURE`.
- Temperature entities for heat-pump supply/return, floor-manifold supply and
  return, and primary indoor temperature; numeric compressor running-frequency
  and target-frequency entities.
- The Bridge Token configured in the Go service (at least 32 printable ASCII
  characters).

The integration has **no third-party Python requirements**.

## Installation

### HACS (recommended)

1. HACS → ⋮ → **Custom repositories**.
2. Repository: `https://github.com/zhang-hz/WarmthPilot-HA`, category:
   **Integration**.
3. Install **WarmthPilot Heatpump Bridge**.
4. Restart Home Assistant.
5. **Settings → Devices & services → Add integration → WarmthPilot Heatpump
   Bridge**.

### Manual

Copy `custom_components/heatpump_bridge/` into your HA configuration directory,
restart Home Assistant, then add the integration from the UI.

## Configuration

The config flow has two steps:

1. **Connection**
   - Server URL, Bridge Token.
   - Midea `climate` entity.
   - Supply / return / floor-supply / floor-return / primary indoor temperature
     entities. `floor_supply_temp_entity` (分水器进水) is required in 0.2.5 and
     snapshots report its value/age as `t_sup_fh`.
   - Optional secondary indoor temperature, three auxiliary indoor
     temperature entities, and an outdoor fallback entity.
   - Compressor running frequency (`compressor_frequency_entity`) and target
     frequency (`compressor_target_frequency_entity`) entities, both required.
2. **Safety and polling**
   - Poll interval, heartbeat/sensor timeouts.
   - Optional `availability_freshness`: treat readable values as fresh
     (`age=0`) for integrations that only report value changes, such as
     Mijia. Default off; a device that silently stops while its entity stays
     available is not detected by data age.
   - Local hard limits (default 25–38 °C).
   - Three-point safe curve (default 15 °C→27 °C, 5 °C→31 °C, −5 °C→35 °C).
   - Optional `notify.*` service.

The integration verifies the token with
`GET /internal/v1/bridge/ping` before saving. A 401/403 blocks the flow; a
network timeout allows an offline installation that shows `DISCONNECTED` and
retries in the background. If the token is later rejected, Home Assistant
starts a **reauthentication** flow. Use **Reconfigure** to change the URL,
token or entity assignments without changing the entry ID or entity IDs.

`server_url` must be HTTPS, or HTTP only for loopback, Tailscale CGNAT
(`100.64.0.0/10`) or `.ts.net` hosts.

## Mode linkage

The plugin has no separate mode switch. It follows the Go main program's
`run_mode`:

- Before the first successful response, and while the main program is in
  `DATA_COLLECTION`, the bridge is **observe-only**: snapshots continue, but no
  `climate.set_temperature` call is made for control, echo probes/restores or
  the local safety fallback, and unexecuted commands are not ACKed.
- `ACTIVE_CONTROL` enables writes; normal control still requires the server FSM
  to be `ACTIVE_CONTROL`.
- On disconnect the last successful mode is used: last observe/unknown never
  writes; last active may use the existing one-shot local fallback.
- Optional **force observe** (`force_observe`, default `false`) is a local hard
  override: no device write is made regardless of the main program mode.
- `bridge_state` exposes `effective_mode` / `writes_allowed` / `force_observe`
  / `mode_reason`.

Each snapshot carries `ha_status` (schema 1) with force-observe, effective mode,
reason, last server mode, bridge state, fallback activity and last success time.
The main program uses it to confirm HA state and suppress command delivery.

**Upgrade order:** upgrade the Go main program before this HA integration. The
0.2.4 integration sends `ha_status` and 0.2.5 adds `t_sup_fh`; older Go binaries
reject the unknown fields. After upgrading to 0.2.5, use **Reconfigure** to add
the required `floor_supply_temp_entity` before the integration can reload.

## Safety boundary

- The only device write is `climate.set_temperature`.
- Never writes HVAC mode, power, defrost, pump, fan, swing or preset.
- Target is an integer °C, within the local hard limits, and at most **1 °C**
  from the target reported in the current snapshot.
- Commands are suppressed during server `DEFROST_LOCK`,
  `SENSOR_FAULT_HOLD`, `MANUAL_OVERRIDE_PAUSED`, data-collection mode for
  normal control, and while a local safe-fallback episode is active.
- A local safe-fallback episode writes at most one safe target, within the
  local limits and 1 °C of the last reported target. If no such integer exists,
  the integration keeps the alarm and does not write.
- The server derives compressor run state from the actual frequency (`> 0`);
  the target frequency is recorded and displayed, not used by the control
  algorithm.
- No HA Long-Lived Access Token is stored or sent to the Go service.

## Entities

All entities are diagnostic and read-only:

- `sensor.<bridge>_bridge_state` — `CONNECTED` / `DISCONNECTED` /
  `SAFE_FALLBACK` / `SENSOR_FAULT` / `CONFIG_ERROR`.
- `sensor.<bridge>_last_successful_heartbeat`
- `sensor.<bridge>_last_command`
- `sensor.<bridge>_server_fsm`
- `sensor.<bridge>_fallback_outdoor_temperature`
- `sensor.<bridge>_last_safety_target`
- `binary_sensor.<bridge>_server_connected`
- `binary_sensor.<bridge>_safe_fallback_active`

The integration also supports HA diagnostics download; the Bridge Token is
redacted.

## Troubleshooting

| Symptom | Check |
| --- | --- |
| `CONFIG_ERROR` | Token/URL; HA offers reauthentication; server logs |
| `DISCONNECTED` | Go bridge reachable from HA, port, Tailscale, URL scheme |
| `SAFE_FALLBACK` | Go service heartbeat and core sensor freshness; notification text |
| Commands stay pending | Server FSM/run mode, reported target, command TTL, local limits |
| HACS validation | Brand assets, manifest keys, repository topics/release |

Safe-fallback notifications explain the trigger, outdoor source, baseline,
safe-curve target and whether a write was performed. The integration never
restores the pre-outage target itself; the Go service re-establishes control.

## Development

```bash
python -m venv .venv
.venv/bin/pip install -r requirements_test.txt
.venv/bin/python -m pytest custom_components/heatpump_bridge/tests -q
```

The suite covers config flow/reauth/reconfigure, snapshot freshness and units,
command gates, ACK/idempotency, safe fallback, Store failures, diagnostics and
unload/reload. Tests use fake bridge/HA state and do not contact Midea cloud or
a real heat pump.

## Limitations

- The Go service and PWA are separate; this integration cannot control the
  heat pump without them.
- Real HAOS + Midea cloud/heat-pump latency and Tailscale/Caddy deployment still
  require site acceptance.
- Store write-failure detection relies on HA's `Store` internal seam; retest
  after major HA upgrades.
