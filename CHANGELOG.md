# Changelog

## 0.2.5

- Add required `floor_supply_temp_entity` (manifold inlet / 分水器进水) and
  report it as `t_sup_fh` with an age in every snapshot.
- Keep the new sensor non-core: missing/stale values never trigger local safe
  fallback; the Go service falls back to the heat-pump supply proxy.
- Update config flow, reconfigure, translations and tests for the new required
  entity. Existing entries must add it via Reconfigure after upgrading.
- Upgrade the Go main program before this integration: older Go binaries reject
  the new snapshot field.

## 0.2.4

- Add optional `force_observe` (default false) as a hard local override: no
  device write is made regardless of the Go main program `run_mode`.
- Send an additive `ha_status` block with each snapshot: schema version,
  force-observe, effective mode, writes-allowed, mode reason, last server mode,
  bridge state, fallback activity and last success time.
- `bridge_state` exposes `force_observe` and `mode_reason` alongside the existing
  `effective_mode` / `writes_allowed`.
- The Go main program uses `ha_status` to confirm HA state and suppress pending
  command delivery when HA is force-observing or not writable.

## 0.2.3

- Link the bridge write gate to the Go main program `run_mode`.
- Default/unknown is observe: snapshots continue but no control, echo-probe,
  echo-restore or local-fallback writes are issued, and commands are not ACKed.
- `DATA_COLLECTION` blocks every write; `ACTIVE_CONTROL` enables normal writes.
- Disconnects use the last successful mode; observe/unknown never falls back.
- `bridge_state` exposes `effective_mode` / `writes_allowed`.

## 0.2.2

- Add optional `availability_freshness` for integrations that only report value
  changes (for example Mijia). When enabled, readable entities are sent with
  `age=0`; `unavailable`/`unknown`/non-numeric values still fault. Default off.
- Document that a device which silently stops while its entity stays available
  cannot be detected by data age in this mode.

## 0.2.1

- Add three optional auxiliary indoor temperature sensors
  (`aux_indoor_temp_1_entity` … `_3`) recorded in `t_in_map`.
- Make the initial bridge poll asynchronous so HA entry setup never waits for
  the first network request; diagnostics populate after it completes.

## 0.2.0

- Use the Midea actual compressor frequency and target frequency entities.
- Snapshot sends `comp_freq_hz` / `comp_target_freq_hz`; compressor run state is
  derived by the Go server from actual frequency > 0.
- Remove the legacy capacity-demand configuration key.
- Record/display actual and target frequency in the PWA and telemetry.

## 0.1.1

- Add MIT license required by HACS.
- Add HACS validation and pytest CI workflows.

## 0.1.0

- Initial Home Assistant custom integration for the WarmthPilot bridge.
- Config flow, reauthentication/reconfiguration, diagnostics entities, local
  safe-fallback watchdog, persistent Store, command idempotency and ACK.
- HA 2026.10.4 / pytest-homeassistant-custom-component 0.13.375 test suite.
