# MQTT Payload Schema

**Canonical reference for the JSON schemas and topic structure DragonSync publishes to MQTT.**

This document is the single source of truth for the MQTT wire format. Operator-facing setup guides (broker config, Home Assistant discovery, automations) live in [WarDragon docs → MQTT & HA Integration](https://github.com/alphafox02/WarDragon/blob/main/docs/integration/mqtt-homeassistant.md) and link back here for field details.

All payloads are produced by `sinks/mqtt_sink.py`. When in doubt, the code is authoritative.

---

## Topic Structure

Every topic DragonSync may publish. `<id>` is the drone ID (e.g. `drone-F6Q8D244C00CL2KF`). `<seen_by>` is the WarDragon kit ID. `<kit_id>` is the WarDragon kit identifier (e.g. `wardragon-G6PA14100J63`).

> **Per-kit scoping (v2.0+, every build since January 2026):** System and service topics include a `<kit_id>` segment so multiple WarDragon kits can share a single MQTT broker without colliding on retained state. Drone, aircraft, and signal topics are unchanged — they're already correctly identified by drone ID or `seen_by`. Consumers should subscribe to the wildcard form (`wardragon/system/+/attrs`) to receive every kit, or to a specific kit (`wardragon/system/wardragon-G6PA14100J63/attrs`).

| Topic | Retained | Purpose |
|-------|----------|---------|
| `wardragon/service/<kit_id>/availability` | yes | LWT — `online` while DragonSync runs on this kit, `offline` on shutdown/crash. Per-kit so multiple kits don't collide. |
| `wardragon/drones` | configurable | Aggregate drone state (all detected drones from all kits; `seen_by` payload field identifies which kit) |
| `wardragon/drone/<id>` | configurable | Per-drone state — same JSON as aggregate. Multi-kit cooperative: when two kits see the same drone they update the same retained payload (last writer wins; live messages on `wardragon/drones` carry full per-kit attribution via `seen_by`) |
| `wardragon/drone/<id>/availability` | yes | `online`/`offline` for the drone tracker |
| `wardragon/drone/<id>/state` | yes | HA `device_tracker` textual state (`None` initially) |
| `wardragon/drone/<id>/pilot_attrs` | yes | Pilot location attributes (small JSON) |
| `wardragon/drone/<id>/pilot_state` | yes | HA pilot tracker textual state |
| `wardragon/drone/<id>/pilot_availability` | yes | `online` when pilot location is known |
| `wardragon/drone/<id>/home_attrs` | yes | Home location attributes (small JSON) |
| `wardragon/drone/<id>/home_state` | yes | HA home tracker textual state |
| `wardragon/drone/<id>/home_availability` | yes | `online` when home location is known |
| `wardragon/aircraft` | no | ADS-B aircraft state (high-volume; not retained) |
| `wardragon/signals` | configurable | Aggregate FPV/RF signal alerts |
| `wardragon/signals/<seen_by>` | configurable | Per-sensor signal feed (only with `mqtt_ha_signal_tracker = true`) |
| `wardragon/signals/<seen_by>/state` | configurable | HA signal tracker textual state |
| `wardragon/signals/<seen_by>/availability` | yes | `online` whenever a signal arrives |
| `wardragon/signals/availability` | yes | Marks signals offline at shutdown |
| `wardragon/system/<kit_id>/attrs` | no | WarDragon kit telemetry, scoped per kit |
| `wardragon/system/<kit_id>/state` | no | Kit textual state, scoped per kit |
| `wardragon/system/<kit_id>/availability` | yes | `online` while kit telemetry is publishing, scoped per kit |
| `homeassistant/sensor/<unique_id>/config` | yes | HA sensor discovery configs (when `mqtt_ha_enabled = true`). Per-drone IDs (`wardragon_drone_<drone_id>_*`) shared across kits; per-kit system IDs (`wardragon_drone_<kit_id>_system_*`) scoped per kit. |
| `homeassistant/device_tracker/<unique_id>/config` | yes | HA device_tracker discovery configs (same scoping rules) |

Availability topics carry the literal string `online` or `offline` (no JSON).

### Kit identity lifecycle

- DragonSync resolves its kit identity via `wardragon_monitor`, which reads the system serial via `dmidecode` (with MAC-address fallback) and publishes it on a ZMQ status channel.
- A fast-read cache at `/var/lib/wardragon/kit-id` is populated by `wardragon_monitor` on each successful read. DragonSync seeds `KIT_ID` from this cache at startup so warm boots have full kit-scoped MQTT (including LWT) from the very first connection.
- **Cold first boot** (no cache yet): DragonSync connects to the broker immediately so drone, aircraft, and signal publishes are not delayed. System/service kit-scoped publishes are deferred until the first ZMQ status message resolves the kit ID (typically within ~30 seconds). LWT is not set this run; subsequent boots are warm and have full LWT support.
- **Hardware swap**: if the cache file pre-dates a hardware change, delete `/var/lib/wardragon/kit-id` before booting so the new hardware re-populates the cache cleanly.
- **Broken `wardragon_monitor`**: drones, aircraft, and signals continue to publish normally. System/service kit-scoped topics stay silent rather than publishing under a placeholder identity. Warning/error logs escalate at 2 minutes, 5 minutes, and every 30 minutes thereafter.

> **LWT semantics**: paho-mqtt allows only one Will Topic per connection, set before connect. DragonSync uses it for `wardragon/service/<kit_id>/availability`. Ungraceful death (SIGKILL, power loss) flips that topic to `offline`. The kit-level `wardragon/system/<kit_id>/availability` is not an LWT — it's a heartbeat that operators should treat as authoritative via attrs message presence: if `wardragon/system/<kit_id>/attrs` hasn't published in >60 seconds, the kit is unhealthy regardless of what the availability topics say.

---

## Drone Payload

Published to **`wardragon/drones`** (aggregate, one message per drone update) and **`wardragon/drone/<id>`** (per-drone, latest state). **Identical JSON on both topics.** Source: `_drone_to_state` in `sinks/mqtt_sink.py`.

| Field | Type | Always present | Notes |
|-------|------|-----------------|-------|
| **Identity** ||||
| `id` | string | yes | Drone identifier (e.g. `drone-F6Q8D244C00CL2KF`, `drone-AABBCCDDEEFF` for BLE MAC). An encrypted DJI O4 drone without DragonScope is `drone-alert-<hash>`, see [Alerts](#alerts) |
| `id_type` | string | yes (may be empty) | RID ID type (e.g. `Serial Number (ANSI/CTA-2063-A)`, `CAA Assigned Registration ID`) |
| `description` | string | yes (may be empty) | Self-reported description. For DJI: `DJI O4 (Decrypted)`, `DJI Encrypted (O4) (alert)`, `DJI Mini 5 (O4)`, `DJI Mini 2 (O2)`, etc. For BLE/WiFi RID: operator-programmed self-ID text |
| `mac` | string | yes (may be empty) | Transmitter MAC. Empty for OcuSync (RF-only) |
| `caa_id` | string | yes (may be empty) | Civil Aviation Authority registration ID (CAA Assigned RID) |
| `track_type` | string | yes | Always `"drone"` |
| **Position** ||||
| `lat` | float | yes | Latitude (degrees). `0.0` when no fix. On an alert this is near the kit (5-15 m away), not the drone's position |
| `lon` | float | yes | Longitude (degrees) |
| `latitude` | float | yes | Mirror of `lat` for HA `device_tracker` |
| `longitude` | float | yes | Mirror of `lon` for HA `device_tracker` |
| `alt` | float | yes | Altitude HAE / geodetic (meters) |
| `height` | float | yes | Height AGL (meters) |
| `pressure_altitude` | float \| null | no | When present in RID |
| `height_type` | string | yes (may be empty) | RID height reference type |
| **Kinematics** ||||
| `speed` | float | yes | Ground speed (m/s) |
| `vspeed` | float | yes | Vertical speed (m/s) |
| `speed_multiplier` | float \| null | no | RID speed multiplier flag |
| `direction` | float | yes | Heading / course (degrees, 0–360) |
| **Pilot & Home** ||||
| `pilot_lat` | float | yes | Pilot latitude. `0.0` when not detected |
| `pilot_lon` | float | yes | Pilot longitude |
| `home_lat` | float | yes | Home/takeoff latitude. `0.0` when not detected |
| `home_lon` | float | yes | Home/takeoff longitude |
| **UA Type** ||||
| `ua_type` | int \| null | no | UA category code (0–15 per ASTM F3411) |
| `ua_type_name` | string | yes (may be empty) | Human-readable UA category, e.g. `Helicopter or Multirotor` |
| `op_status` | string | yes (may be empty) | RID operational status flag |
| `ew_dir` | string | yes (may be empty) | RID E/W direction segment flag |
| **Operator** ||||
| `operator_id` | string | yes (may be empty) | Operator/pilot ID from RID Operator ID Message |
| `operator_id_type` | string | yes (may be empty) | Operator ID type |
| **FAA RID Lookup** ||||
| `rid_make` | string \| null | no | Manufacturer from FAA RID lookup |
| `rid_model` | string \| null | no | Model from FAA RID lookup |
| `rid_status` | string \| null | no | Registration status |
| `rid_tracking` | string \| null | no | Tracking ID |
| `rid_source` | string \| null | no | Lookup source (e.g. `local-cache`, `faa-api`) |
| `rid_lookup_attempted` | bool | yes | Whether lookup was attempted |
| `rid_lookup_success` | bool | yes | Whether lookup succeeded |
| **Accuracy (RID spec strings)** ||||
| `horizontal_accuracy` | string | yes (may be empty) | Horizontal accuracy category, e.g. `<1m`, `<3m` |
| `vertical_accuracy` | string | yes (may be empty) | |
| `baro_accuracy` | string | yes (may be empty) | |
| `speed_accuracy` | string | yes (may be empty) | |
| `timestamp_accuracy` | string | yes (may be empty) | |
| `gps_accuracy` | float | yes | Numeric form of `horizontal_accuracy` (meters), for HA |
| **Timestamps** ||||
| `timestamp` | string | yes (may be empty) | RID timestamp (legacy field) |
| `rid_timestamp` | string | yes | Mirrors `timestamp` if no separate value |
| `observed_at` | float \| null | no | Kit system time (Unix epoch seconds) when received |
| `last_update_time` | float \| null | no | Internal last-update timestamp |
| **Radio** ||||
| `rssi` | float | yes | Signal strength (dBm) |
| `freq` | float \| null | no | Detection frequency (raw — Hz or MHz depending on source) |
| `freq_mhz` | float \| null | no | Always MHz, normalised from `freq` |
| `transport` | string | yes (may be empty) | Link layer (`WiFi-Beacon`, `WiFi-NAN`, `BT5-LR-Extended`, `OcuSync-O2`, `OcuSync-O3`, `OcuSync-O4`, `lora_css`, etc.) |
| **Metadata** ||||
| `index` | int | yes | RID page index (BT/WiFi only) |
| `runtime` | int | yes | RID runtime counter (seconds) |
| `seen_by` | string \| null | no | WarDragon kit ID (e.g. `wardragon-G6PA14100J63`), the same value as `<kit_id>` in the system topics. `wardragon-unknown` for the first seconds after a kit's very first boot, before its ID is known |

### Notes

- `latitude`/`longitude` duplicate `lat`/`lon` for HA `device_tracker` map placement.
- Fields marked **"yes (may be empty)"** are always in the JSON dict but may be `""`, `0`, or `0.0` when the source didn't provide a value. Fields marked **"no"** may be omitted or `null`.
- Accuracy fields use the RID-spec category strings (e.g. `<1m`, `<3m`, `<10m`).

### Alerts

An alert means a drone is nearby but its position is unknown. A DJI O4 drone
whose position cannot be decrypted (no DragonScope) is published as:

- `id`: `drone-alert-<hash>`, where the hash comes from the drone's own
  broadcast, so two kits hearing the same drone report the same ID. It is not
  the serial number and can change between flights.
- `description`: `DJI Encrypted (O4) (alert)`, or `DJI Encrypted (O4)` when
  the kit has no GPS fix.
- `lat`/`lon`: the kit's position moved 5 to 15 m, so the alert can be shown
  on a map for awareness without covering the kit. The direction and distance
  are fixed per alert ID, so an alert doesn't move around. It is not the
  drone's location. `0.0` when the kit has no GPS fix.
- `alt`, `pilot_*`, `home_*`, `speed` and `direction`: `0.0`.

There is no distance or bearing field. `rssi` is the only hint of how close
the drone is.

### Example payload

DJI O4 detection from dji-receiver:

```json
{
  "id": "drone-F6Q8D244C00CL2KF",
  "description": "DJI O4 (Decrypted)",
  "track_type": "drone",
  "lat": 27.8002846,
  "lon": -82.6686196,
  "latitude": 27.8002846,
  "longitude": -82.6686196,
  "gps_accuracy": 0.0,
  "alt": 65531.0,
  "height": 0.0,
  "speed": 0.0,
  "vspeed": 0.0,
  "direction": 270.0,
  "rssi": -117.0,
  "pilot_lat": 27.8003992,
  "pilot_lon": -82.668568,
  "home_lat": 27.8002961,
  "home_lon": -82.6685738,
  "mac": "",
  "id_type": "Serial Number (ANSI/CTA-2063-A)",
  "ua_type": 0,
  "ua_type_name": "",
  "caa_id": "",
  "operator_id_type": "",
  "operator_id": "",
  "freq": 5756.5,
  "freq_mhz": 5756.5,
  "transport": "OcuSync-O4",
  "seen_by": "wardragon-G6PA14100J63",
  "rid_lookup_attempted": false,
  "rid_lookup_success": false
}
```

---

## Pilot / Home Attribute Payloads

Published to **`wardragon/drone/<id>/pilot_attrs`** and **`wardragon/drone/<id>/home_attrs`**. Small payloads sized for HA `device_tracker` consumption.

```json
{
  "latitude": 27.8003992,
  "longitude": -82.668568,
  "gps_accuracy": 0.0
}
```

---

## Reading a signal

Every RF-only detection uses the same fields, whatever technology produced it.
A consumer doesn't need to know the technology to use them:

| Field | Use it for |
|-------|------------|
| `uid` | The key. One contact keeps one `uid` for its lifetime, across frequency hops. Treat it as an opaque string: prefixes differ by technology and new ones will appear |
| `callsign` | The name to show an operator |
| `signal_type` | The kind of RF, e.g. `fpv`, `gfsk_fhss`, `lora_css`. It names the modulation, not the protocol, so different protocols can share one |
| `source` | How the detection was confirmed. Useful as detail, not as a name or a key |
| `lat` / `lon` | Where to draw it: a marker near the kit, not the transmitter's location |
| `center_hz`, `rssi`, `snr_db` | What was heard and how strongly |

New `signal_type` and `source` values are added as sensors gain technologies.
Show a signal with an unfamiliar value rather than dropping it. When a link
reports a real position, it is also published on the drone topic as a normal
drone (see the table below), and that is the place to read its position.

## Signal naming

A contact is named by its identifier, never by `source`. `source` says how a
detection was confirmed (`sik_confirm`, `sik_reasm`, `mlrs_confirm`); it is a
separate field and does not belong in a display name, because every contact of
a kind would then read alike.

The RF-only name is the elevated drone key without its `drone-` prefix, which
is reserved for a link that has produced a position:

| contact | `callsign` (RF-only) | drone key once it has GPS |
|---------|----------------------|---------------------------|
| FHSS link | `900FHSS-NETID-25` | `drone-900FHSS-NETID-25` |
| mLRS | `MLRS-LINK-1A2B` | `drone-MLRS-LINK-1A2B` |
| FPV | the sensor's ID, e.g. `fpv-alert-5945.200MHz`; `FPV-5945MHz` when it sends none | none — analog FPV has no RF identity |

DragonSig publishes these names in `Basic ID`, so DragonSync reuses
that string rather than rebuilding it and the two cannot drift apart.

Links of different protocols can share a `signal_type` and a link number.
Each protocol still gets its own `uid`, throttle and track, so two such
links never merge into one contact.

When the sensor can distinguish two contacts using the same link number,
it can supply a stable `link_instance` (1–16 uppercase letters or digits).
Include the full callsign in `Basic ID.id` on every message with an instance.
Use 1–64 ASCII letters, digits, underscores or hyphens, starting with a
letter or digit. Existing address labels must still match the link and instance.
For example, a sensor can call two contacts `Scout-7` and `Scout-8` and
assign instances `A` and `B`. The instance separates their signal UIDs
and drone IDs. The callsign is for display and never routes an update.
For a fix, repeat the identity, include `reported_position` and leave
the legacy MAVLink position flag false. The drone's optional `callsign`
is also available in MQTT, the API, CoT and the Lattice alias.
A missing instance keeps the original unsuffixed identity. DragonSync
passes through the optional `chip_family` field. Neither chip family
nor frequency determines which contact to refresh.

Pinned by `tests/test_signal_ingest_callsign.py` and `tests/test_reported_position.py`.

### Optional producer contact

An RF-only producer can supply an opaque `contact_id` in its single
`Signal Info` block. For example, a sensor might send
`{"source":"example_candidate","alert":true,"signal_type":"example","contact_id":"001A","center_hz":123000000}`.
Use Basic ID for the operator-facing callsign. If absent, the contact ID
is the callsign. The signal UID is `signal-contact-example-001A`,
independent of frequency. Distinct IDs have separate throttles. The ID
is case-sensitive; leading zeros matter. It is not a device serial.

An explicit boolean `alert: true`, nonempty non-ignored source, and
`signal_type` (ASCII letter followed by up to 31 ASCII letters, digits or
underscores) are required. The ID is 1-64 ASCII letters, digits,
underscores or hyphens, starting with a letter or digit. Do not combine
it with a Net ID, link ID or MAVLink fix. Invalid contact envelopes are
discarded. Omit the key entirely for an unaddressed signal. The receiver
still needs a location; an offset signal marker is not an aircraft position.

---

## Signal Payload

FPV / RF signal detections published to **`wardragon/signals`**. Source: `_signal_to_state`.

| Field | Type | Notes |
|-------|------|-------|
| `uid` | string | Stable detection UID |
| `contact_id` | string | Optional producer contact, also in the signals API and CoT remarks |
| `signal_type` | string | Kind of RF, e.g. `fpv`, `gfsk_fhss`, `lora_css`. Open set — see **Reading a signal** |
| `source` | string \| null | How the detection was confirmed, e.g. `confirm`, `sik_reasm`, `mlrs_confirm`. Open set |
| `callsign` | string \| null | Display name — see **Signal naming** above |
| `description` | string \| null | Free-text description |
| `center_hz` | float \| null | Centre frequency (Hz) |
| `bandwidth_hz` | float \| null | Bandwidth (Hz) |
| `pal` | float \| null | PAL detection confidence |
| `ntsc` | float \| null | NTSC detection confidence |
| `rssi` | float \| null | Signal strength (dBm) |
| `snr_db` | float \| null | Signal-to-noise ratio, when the sensor measured it |
| `noise_floor_db` | float \| null | Noise floor, when the sensor measured it |
| `sensor_lat` | float \| null | Kit latitude. On `*_reasm` messages, the drone's decoded latitude |
| `sensor_lon` | float \| null | Sensor longitude |
| `sensor_alt` | float \| null | Sensor altitude |
| `lat` | float | Display position: `sensor_lat`/`sensor_lon` moved by a fixed offset of up to `radius_m`. The offset is the same for every message from one signal. For awareness only, not the transmitter's location |
| `lon` | float | Detection longitude |
| `latitude` | float | Mirror of `lat` |
| `longitude` | float | Mirror of `lon` |
| `alt` | float | Detection altitude |
| `radius_m` | float | Uncertainty radius (meters) |
| `gps_accuracy` | float | Mirror of `radius_m` for HA |
| `seen_by` | string \| null | WarDragon kit ID |
| `observed_at` | float \| null | Unix epoch seconds |

---

## Aircraft Payload

ADS-B aircraft published to **`wardragon/aircraft`** (when `mqtt_aircraft_enabled = true`). Source: `_aircraft_to_state`. **Not retained** (high-volume).

| Field | Type | Notes |
|-------|------|-------|
| `icao` | string | ICAO 24-bit hex (uppercase) |
| `callsign` | string | Flight number/callsign |
| `registration` | string | Tail number |
| `lat` | float | Latitude |
| `lon` | float | Longitude |
| `latitude` | float | Mirror of `lat` |
| `longitude` | float | Mirror of `lon` |
| `alt` | float | Altitude (feet, geometric preferred, falls back to barometric) |
| `altitude_ft` | float | Mirror of `alt` |
| `speed` | float | Ground speed (knots) |
| `speed_kt` | float | Mirror of `speed` |
| `track` | float | True track (degrees) |
| `heading` | float | Mirror of `track` |
| `vertical_rate` | float \| null | Barometric vertical rate (ft/min) |
| `squawk` | string | Mode A squawk code |
| `category` | string | ADS-B emitter category |
| `on_ground` | bool | Ground state |
| `nac_p` | float \| null | NACp (positional accuracy) |
| `nac_v` | float \| null | NACv (velocity accuracy) |
| `rssi` | float \| null | Receiver signal strength (dBFS from readsb) |
| `seen_by` | string \| null | WarDragon kit ID |
| `track_type` | string | Always `"aircraft"` |

---

## System (Kit) Payload

WarDragon kit telemetry published to **`wardragon/system/<kit_id>/attrs`**. Source: `publish_system`.

| Field | Type | Notes |
|-------|------|-------|
| `id` | string | Kit ID (e.g. `wardragon-G6PA14100J63`). The kit's identity; use this to key on a kit. |
| `callsign` | string | Display name from `kit_callsign`; the Kit ID when none is set. Do not key on it. |
| `latitude` | float | Kit GPS latitude |
| `longitude` | float | Kit GPS longitude |
| `hae` | float | Kit altitude HAE (meters) |
| `cpu_usage` | float | CPU percent |
| `memory_total_mb` | float | Total RAM (MB) |
| `memory_available_mb` | float | Available RAM (MB) |
| `disk_total_mb` | float | Total disk (MB) |
| `disk_used_mb` | float | Used disk (MB) |
| `temperature_c` | float | Mainboard temperature (°C) |
| `uptime_s` | float | System uptime (seconds) |
| `pluto_temp_c` | float \| null | DragonSDR PlutoSDR temperature (°C) |
| `zynq_temp_c` | float \| null | DragonSDR Zynq SoC temperature (°C) |
| `speed_mps` | float | Kit ground speed (GPS) |
| `track_deg` | float | Kit course (degrees) |
| `gps_fix` | bool | GPS fix valid |
| `time_source` | string \| null | e.g. `gpsd`, `system` |
| `gpsd_time_utc` | string \| null | UTC time from gpsd |
| `updated` | int | Unix epoch seconds when published |

---

## Related

- [Operator setup guide (WarDragon docs)](https://github.com/alphafox02/WarDragon/blob/main/docs/integration/mqtt-homeassistant.md) — broker config, HA auto-discovery, automation examples, troubleshooting.
- `sinks/mqtt_sink.py` — implementation; the source of truth if this doc ever drifts.
