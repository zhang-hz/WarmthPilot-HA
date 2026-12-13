Home Assistant bridge for WarmthPilot.

Reads the Midea climate entity, compressor running/target frequency sensors and temperature sensors, reports snapshots to
the WarmthPilot Go service, and executes only the target-water temperature
write. Includes local safe fallback, command idempotency, diagnostics and
reauthentication.

Requires the WarmthPilot Go service. See the README for configuration and the
safety boundary.
