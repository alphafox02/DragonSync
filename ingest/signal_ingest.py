#!/usr/bin/env python3
"""
Copyright 2025-2026 CEMAXECUTER LLC.

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

Unless required by applicable law or agreed to in writing, software
distributed under the License is distributed on an "AS IS" BASIS,
WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
See the License for the specific language governing permissions and
limitations under the License.
"""

import datetime
import hashlib
import logging
import math
import re
import threading
import time
import xml.etree.ElementTree as ET
from typing import Any, Callable, Dict, List, Optional, Tuple

import zmq

logger = logging.getLogger(__name__)

# Accepted Signal Info.source values (strict equality). Producers emit
# these; unrecognized labels are ignored downstream.
_ACCEPTED_SIGNAL_SOURCES = frozenset({
    "confirm",
    "sik_confirm",
    "sik_alive_no_gps",
    "sik_reasm",
    "sik_gps_repaired",
    "sik_position_hint",
    "mlrs_confirm",
    "mlrs_reasm",
    "elrs_confirm",
    "w_confirm",
})

# A source not listed above is still accepted when the producer marks the
# message with "alert": true in Signal Info, so new producer tiers need no
# change here. Listed sources need no flag.

# Firehose-rate; drop silently to keep the unknown-source log useful.
_IGNORED_SIGNAL_SOURCES = frozenset({"energy"})

# Sources that carry position updates and bypass the per-UID send throttle
# (they can share a UID with a more frequent presence source).
_UNTHROTTLED_SIGNAL_SOURCES = frozenset({
    "sik_reasm",
    "sik_gps_repaired",
    "mlrs_reasm",
})


def _now_utc() -> datetime.datetime:
    return datetime.datetime.utcnow()


def _parse_number_with_unit(value: Any) -> Optional[float]:
    """Parse a Location/Vector Message numeric field.

    DragonSig's FPV emit sends bare JSON numbers (104.25) while its SiK
    emit wraps the same fields as F3411-style strings with unit suffixes
    ("104.250000 m" or "0.0 m/s"). Accept both by stripping any
    whitespace-separated tail on strings before float().
    """
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str):
        head = value.strip().split(None, 1)[0] if value.strip() else ""
        if not head:
            return None
        try:
            return float(head)
        except ValueError:
            return None
    return None


def _receiver_fix(lat, lon, alt):
    """An RF marker needs a real anchor, not a missing-fix placeholder."""
    try:
        lat, lon, alt = float(lat), float(lon), float(alt or 0.0)
    except (TypeError, ValueError, OverflowError):
        return None
    if not (-90 < lat < 90 and -180 <= lon <= 180) or (lat == 0 and lon == 0):
        return None
    return lat, lon, alt if math.isfinite(alt) else 0.0


def _stable_offset(seed: str, radius_m: float) -> Tuple[float, float]:
    if radius_m <= 0:
        return 0.0, 0.0
    digest = hashlib.sha1(seed.encode("utf-8")).digest()
    angle = (digest[0] / 255.0) * (2.0 * math.pi)
    distance = (digest[1] / 255.0) * radius_m
    d_north = math.cos(angle) * distance
    d_east = math.sin(angle) * distance
    return d_north, d_east


def _offset_latlon(lat: float, lon: float, radius_m: float, seed: str) -> Tuple[float, float]:
    d_north, d_east = _stable_offset(seed, radius_m)
    meters_per_deg_lat = 111320.0
    lat_rad = math.radians(lat)
    meters_per_deg_lon = 111320.0 * max(math.cos(lat_rad), 1e-6)
    return lat + (d_north / meters_per_deg_lat), lon + (d_east / meters_per_deg_lon)


# Address ranges are specific to the publisher and signal family. A new
# alert source does not automatically gain permission to report positions.
_LINK_LIMITS = {
    ("mlrs_confirm", "lora_css"): 0xFFFF,
    ("elrs_confirm", "lora_css"): 0xFFFF,
    ("w_confirm", "fpv"): 0xFFFFFF,
}


def _valid_link(data: Dict[str, Any]) -> bool:
    source, family = data.get("source"), data.get("signal_type")
    if not isinstance(source, str) or not isinstance(family, str):
        return False
    if source not in _ACCEPTED_SIGNAL_SOURCES:
        return False
    limit = _LINK_LIMITS.get((source, family))
    link = data.get("link_id")
    return (limit is not None and type(link) is int and 0 <= link <= limit
            and data.get("net_id") is None)


def _parse_fpv_alert(message: Any) -> Optional[Dict[str, Any]]:
    if not isinstance(message, list):
        return None

    data: Dict[str, Any] = {
        "signal_type": "fpv",
        "source": "unknown",
    }
    have_signal_info = False
    basic_ids = 0

    for item in message:
        if not isinstance(item, dict):
            continue
        if "Basic ID" in item:
            basic_ids += 1
            basic = item["Basic ID"]
            if not isinstance(basic, dict):
                return None
            data["alert_id"] = basic.get("id")
            data["description"] = basic.get("description")
        if "Location/Vector Message" in item:
            loc = item["Location/Vector Message"]
            data["sensor_lat"] = loc.get("latitude")
            data["sensor_lon"] = loc.get("longitude")
            data["sensor_alt"] = _parse_number_with_unit(loc.get("geodetic_altitude"))
            data["speed"] = _parse_number_with_unit(loc.get("speed"))
            data["vert_speed"] = _parse_number_with_unit(loc.get("vert_speed"))
            data["height_agl"] = _parse_number_with_unit(loc.get("height_agl"))
            data["direction"] = loc.get("direction")
            data["op_status"] = loc.get("op_status")
        if "Self-ID Message" in item:
            self_id = item["Self-ID Message"]
            data["self_id"] = self_id.get("text")
        if "Frequency Message" in item:
            freq = item["Frequency Message"]
            data["frequency_hz"] = freq.get("frequency")
        if "Signal Info" in item:
            sig = item["Signal Info"]
            if not isinstance(sig, dict):
                return None
            if have_signal_info and any(k in sig or k in data for k in
                                        ("contact_id", "reported_position", "link_instance")):
                # Never compose a contact identity from separate observations.
                return None
            have_signal_info = True
            data["source"] = sig.get("source", data.get("source"))
            data["center_hz"] = sig.get("center_hz")
            data["bandwidth_hz"] = sig.get("bandwidth_hz")
            data["pal_conf"] = sig.get("pal_conf")
            data["ntsc_conf"] = sig.get("ntsc_conf")
            data["rssi"] = sig.get("rssi")  # Signal strength in dBm
            if sig.get("signal_type"):
                data["signal_type"] = sig["signal_type"]
            data["net_id"] = sig.get("net_id")
            data["baud_rate"] = sig.get("baud_rate")
            data["has_mavlink"] = sig.get("has_mavlink")
            # Logical link address, when the producer supplies one.
            data["link_id"] = sig.get("link_id")
            # Optional sub-type reported by the sensor. Passed through when
            # present; two contacts can share an identifier.
            data["chip_family"] = sig.get("chip_family")
            data["crc_repaired"] = sig.get("crc_repaired")
            # Strictly the JSON boolean, so a malformed value never promotes.
            data["alert"] = sig.get("alert") is True
            if "link_instance" in sig:
                instance = sig["link_instance"]
                if (not _valid_link(sig) or "contact_id" in sig
                        or sig.get("has_mavlink", False) is not False
                        or not isinstance(instance, str)
                        or not re.fullmatch(r"[A-Z0-9]{1,16}", instance)):
                    return None
                data["link_instance"] = instance
            if "reported_position" in sig:
                # Never combine two position authorities or an opaque contact
                # with a link address. Legacy observations take the usual path.
                if ("contact_id" in sig or not data["alert"] or not sig.get("signal_type") or
                        data["has_mavlink"] is not False or sig.get("crc_repaired", False) is not False):
                    return None
                data["reported_position"] = sig["reported_position"]
            if "contact_id" in sig:
                # Opaque producer address, never a drone key. Require an
                # explicit alert and an unambiguous, bounded UID namespace.
                contact = sig["contact_id"]
                family = sig.get("signal_type")
                source = sig.get("source")
                if (not data["alert"] or not isinstance(source, str) or not source.strip()
                        or source in _IGNORED_SIGNAL_SOURCES
                        or not isinstance(family, str) or not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,31}", family)
                        or not isinstance(contact, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", contact)
                        or data["net_id"] is not None or data["link_id"] is not None
                        or data["has_mavlink"]):
                    return None
                data["contact_id"] = contact
                if data["bandwidth_hz"] == 0:
                    data["bandwidth_hz"] = None
            # Signal-to-noise and the floor it was measured against. The
            # sensor omits them when it has no measurement, so absent and
            # zero stay distinguishable - zero is a real SNR.
            data["snr_db"] = sig.get("snr_db")
            data["noise_floor_db"] = sig.get("noise_floor_db")

    if "link_instance" in data:
        # The sensor supplies the complete callsign. It never selects the track key.
        label = data.get("alert_id")
        if (basic_ids != 1 or not isinstance(label, str)
                or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", label)):
            return None
        # A label in the old address format must still agree with the address.
        if label.startswith(("FPV-LINK-", "MLRS-LINK-", "ELRS-LINK-")) and label != _link_key(data):
            return None

    if not data.get("center_hz") and data.get("frequency_hz"):
        data["center_hz"] = data.get("frequency_hz")

    if not data.get("center_hz"):
        return None

    return data


def _is_elrs_link(alert: Dict[str, Any]) -> bool:
    # Both protocols publish lora_css. The numeric addresses are unrelated;
    # neither the hopping frequency nor the display label identifies a family.
    return alert.get("signal_type") == "lora_css" and alert.get("source") == "elrs_confirm"


def _link_label(alert: Dict[str, Any]) -> str:
    address = f"{int(alert['link_id']):04X}"
    instance = alert.get("link_instance")
    return f"{address}-{instance}" if instance else address


def _link_key(alert: Dict[str, Any]) -> str:
    if (alert.get("signal_type") or "fpv") == "fpv":
        family = "FPV"
    else:
        family = "ELRS" if _is_elrs_link(alert) else "MLRS"
    return f"{family}-LINK-{_link_label(alert)}"


def _rf_drone_id(alert: Dict[str, Any]) -> Optional[str]:
    """Stable drone-dict key for an RF-intercepted link, or None.

    Uses the link's logical address so the track survives frequency hopping.
    Returns None when the link carries no such address.
    """
    net_id = alert.get("net_id")
    if net_id is not None:
        return f"drone-900FHSS-NETID-{net_id}"
    link_id = alert.get("link_id")
    if link_id is not None:
        try:
            return "drone-" + _link_key(alert)
        except (TypeError, ValueError):
            return None
    return None


def _reported_drone(alert, now, seen_by):
    """Accept explicit target fixes from trusted publishers, never the sensor fix.

    Units: UTC epoch milliseconds, decimal degrees, metres and m/s.
    Verification belongs to the publisher; the age limit bounds delivery lag.
    """
    from core.drone import Drone

    if not _valid_link(alert):
        return None
    # Keep the old address check for producers without an instance.
    drone_id = _rf_drone_id(alert)
    if not alert.get("link_instance") and alert.get("alert_id") != _link_key(alert):
        return None

    fix = alert["reported_position"]
    if not isinstance(fix, dict) or fix.get("verified") is not True:
        return None
    stamp = fix.get("observed_at_ms")
    if type(stamp) is not int or not 0 <= int(now * 1000) - stamp <= 5000:
        return None
    lat, lon = fix.get("latitude"), fix.get("longitude")
    alt, speed, course = fix.get("altitude_m"), fix.get("speed_mps"), fix.get("course_deg")
    freq, rssi = alert.get("center_hz"), alert.get("rssi")
    # A missing or null altitude means unknown, never zero.
    values = ((lat, lon, speed, course, freq) + (() if alt is None else (alt,))
              + (() if rssi is None else (rssi,)))
    try:
        if not all(type(v) in (int, float) and math.isfinite(v) for v in values):
            return None
    except OverflowError:  # unbounded JSON integer outside floating-point range
        return None
    if (not -90 <= lat <= 90 or not -180 <= lon <= 180 or (lat == 0 and lon == 0)
            or not 0 <= course < 360 or speed < 0 or freq <= 0):
        return None

    drone = Drone(
        id=drone_id, lat=lat, lon=lon, alt=alt, speed=speed, direction=course,
        vspeed=0.0, height=0.0, pilot_lat=0.0, pilot_lon=0.0, mac="",
        description=alert["alert_id"] + " (reported position)",
        rssi=int(rssi) if rssi is not None else None, transport=alert["signal_type"],
        freq=freq / 1e6, observed_at=stamp / 1000.0, seen_by=seen_by,
    )
    drone.rf_link = True
    if alert.get("link_instance"):
        drone.callsign = alert["alert_id"]
    return drone


def _is_tracked(check: Any, drone_id: str) -> bool:
    """True only on a definite yes; any failure keeps the signal marker."""
    try:
        return callable(check) and check(drone_id) is True
    except Exception:
        return False


def _signal_callsign(alert: Dict[str, Any], signal_type: Optional[str]) -> str:
    """Operator-facing label for a contact.

    Reuses the published identifier when present so the name stays stable as a
    contact goes from presence-only to tracked; otherwise falls back to a
    channel- or type-based label.
    """
    alert_id = alert.get("alert_id")
    if alert_id:
        return str(alert_id)

    if alert.get("contact_id"):
        return alert["contact_id"]

    link_id = alert.get("link_id")
    if signal_type == "fpv" and link_id is not None:
        try:
            return f"FPV-LINK-{int(link_id):04X}"
        except (TypeError, ValueError):
            pass

    center_hz = alert.get("center_hz")
    try:
        return f"FPV-{int(round(float(center_hz) / 1e6))}MHz"
    except (TypeError, ValueError):
        pass

    return signal_type.upper().replace("_", "-") if signal_type not in ("fpv", None) else "FPV"


def _compute_signal_uid(alert: Dict[str, Any]) -> str:
    """Pick the stable CoT/MQTT UID for a parsed Signal Info alert.

    Use the same instance for every update, including frequency changes.
    Only fall back to frequency when the sensor supplies no address.
    """
    signal_type = alert.get("signal_type") or "fpv"
    if alert.get("contact_id"):
        return f"signal-contact-{signal_type}-{alert['contact_id']}"
    net_id = alert.get("net_id")
    if signal_type == "gfsk_fhss" and net_id is not None:
        return f"gfsk_fhss-netid-{net_id}"

    link_id = alert.get("link_id")
    if link_id is not None:
        try:
            if signal_type == "fpv":
                return f"fpv-link-{_link_label(alert)}"
            if _is_elrs_link(alert):
                return f"elrs-link-{_link_label(alert)}"
            return f"lora_css-link-{_link_label(alert)}"
        except (TypeError, ValueError):
            pass

    center_hz = alert.get("center_hz")
    try:
        center_mhz = int(round(float(center_hz) / 1e6))
    except (TypeError, ValueError):
        center_mhz = None
    if center_mhz is not None:
        return f"{signal_type}-alert-{center_mhz}MHz"

    return alert.get("alert_id") or f"{signal_type}-alert-unknown"


def _build_cot(
    alert: Dict[str, Any],
    lat: float,
    lon: float,
    alt: float,
    stale_s: float,
    radius_m: float,
    seen_by: Optional[str],
) -> bytes:
    from utils.cot_builder import build_signal_cot
    return build_signal_cot(alert, lat, lon, alt, stale_s, radius_m, seen_by)


def start_signal_worker(
    *,
    zmq_host: str,
    zmq_port: int,
    # Optional additional publishers to fan in on the same SUB socket. A single
    # subscriber can connect to several sources; each tuple is (host, port).
    extra_endpoints: Optional[List[Tuple[str, int]]] = None,
    cot_messenger: Any,
    signal_manager: Any,
    mqtt_sink: Optional[Any] = None,
    drone_manager: Optional[Any] = None,
    stale_s: float = 30.0,
    radius_m: float = 15.0,
    min_send_interval: float = 2.0,
    confirm_only: bool = True,
    seen_by_provider: Optional[Callable[[], Optional[str]]] = None,
    system_status_provider: Optional[Callable[[], Optional[Any]]] = None,
) -> Tuple[Optional[threading.Thread], Optional[threading.Event]]:
    stop_event = threading.Event()
    last_sent: Dict[str, float] = {}
    last_cleanup = [0.0]  # mutable to allow update in nested function
    CLEANUP_INTERVAL = 300.0  # cleanup every 5 minutes
    ENTRY_TTL = 600.0  # remove entries older than 10 minutes

    def _cleanup_last_sent():
        """Remove stale entries from last_sent to prevent unbounded growth."""
        now = time.time()
        if now - last_cleanup[0] < CLEANUP_INTERVAL:
            return
        last_cleanup[0] = now
        cutoff = now - ENTRY_TTL
        stale = [k for k, v in last_sent.items() if v < cutoff]
        for k in stale:
            del last_sent[k]
        if stale:
            logger.debug("Cleaned up %d stale entries from FPV signal last_sent", len(stale))

    def _get_system_location() -> Optional[Tuple[float, float, float]]:
        if system_status_provider is None:
            return None
        try:
            status = system_status_provider() if callable(system_status_provider) else system_status_provider
        except Exception:
            return None
        if not status:
            return None
        try:
            return float(status.lat), float(status.lon), float(status.alt)
        except Exception:
            return None

    def worker():
        context = zmq.Context()
        socket = context.socket(zmq.SUB)
        socket.connect(f"tcp://{zmq_host}:{zmq_port}")
        logger.info("FPV signal ingest connected to tcp://%s:%s", zmq_host, zmq_port)
        for _h, _p in (extra_endpoints or []):
            socket.connect(f"tcp://{_h}:{_p}")
            logger.info("FPV signal ingest connected to tcp://%s:%s", _h, _p)
        socket.setsockopt_string(zmq.SUBSCRIBE, "")

        poller = zmq.Poller()
        poller.register(socket, zmq.POLLIN)

        try:
            while not stop_event.is_set():
                _cleanup_last_sent()  # periodic cleanup to prevent memory leak
                try:
                    socks = dict(poller.poll(timeout=500))
                except zmq.error.ZMQError as e:
                    if e.errno == getattr(zmq, "ETERM", None):
                        break
                    logger.warning("FPV signal poll error: %s", e)
                    time.sleep(0.5)
                    continue

                if socket not in socks or socks[socket] != zmq.POLLIN:
                    continue

                try:
                    message = socket.recv_json()
                except Exception as e:
                    logger.debug("FPV signal recv failed: %s", e)
                    continue

                try:
                    alert = _parse_fpv_alert(message)
                    if not alert:
                        continue
                    source_val = alert.get("source") or ""
                    flagged = (alert.get("alert") is True and source_val != ""
                               and source_val not in _IGNORED_SIGNAL_SOURCES)
                    if (confirm_only and source_val not in _ACCEPTED_SIGNAL_SOURCES
                            and not flagged):
                        if source_val and source_val not in _IGNORED_SIGNAL_SOURCES:
                            logger.debug(
                                "signal_ingest: dropped unknown source=%r", source_val)
                        continue

                    signal_type = alert.get("signal_type") or "fpv"
                    uid = _compute_signal_uid(alert)
                    source = alert.get("source") or "unknown"
                    alert_id = alert.get("alert_id")
                    now = time.time()
                    # A position can arrive inside the marker cooldown or
                    # without any receiver fix. Keep both paths independent.
                    reported = "reported_position" in alert
                    if reported:
                        seen_by = seen_by_provider() if callable(seen_by_provider) else None
                        drone = _reported_drone(alert, now, seen_by)
                        if drone is None:
                            # Drop the position but keep the link marker.
                            reported = False
                        elif drone_manager is not None and not drone_manager.update_if_newer(drone):
                            continue
                    last = last_sent.get(uid, 0.0)
                    if now - last < min_send_interval:
                        if source_val not in _UNTHROTTLED_SIGNAL_SOURCES:
                            continue
                    sensor_lat = alert.get("sensor_lat")
                    sensor_lon = alert.get("sensor_lon")
                    sensor_alt = alert.get("sensor_alt", 0.0)
                    if "contact_id" in alert or reported:
                        fix = _receiver_fix(sensor_lat, sensor_lon, sensor_alt)
                        if fix is None:
                            fallback = _get_system_location()
                            fix = _receiver_fix(*fallback) if fallback else None
                        if fix is None:
                            continue
                        sensor_lat, sensor_lon, sensor_alt = fix
                    elif sensor_lat is None or sensor_lon is None:
                        system_loc = _get_system_location()
                        if system_loc:
                            sensor_lat, sensor_lon, sensor_alt = system_loc
                    if sensor_lat is None or sensor_lon is None:
                        continue

                    try:
                        base_lat = float(sensor_lat)
                        base_lon = float(sensor_lon)
                    except (TypeError, ValueError):
                        continue

                    # An unplaceable observation must not throttle the first fix.
                    last_sent[uid] = now
                    offset_lat, offset_lon = _offset_latlon(
                        base_lat,
                        base_lon,
                        radius_m,
                        uid,
                    )

                    if not reported:
                        seen_by = seen_by_provider() if callable(seen_by_provider) else None
                    callsign = _signal_callsign(alert, signal_type)

                    signal = {
                        "uid": uid,
                        "signal_type": signal_type,
                        "source": source,
                        "alert_id": alert_id,
                        "callsign": callsign,
                        # Passed through when the sensor supplies it; it can
                        # separate two contacts that share an identifier.
                        "chip_family": alert.get("chip_family"),
                        # The identifiers themselves, so CoT remarks and any
                        # console can name the contact without re-parsing the
                        # callsign string.
                        "net_id": alert.get("net_id"),
                        "link_id": alert.get("link_id"),
                        "snr_db": alert.get("snr_db"),
                        "noise_floor_db": alert.get("noise_floor_db"),
                        "description": alert.get("description"),
                        "self_id": alert.get("self_id"),
                        "center_hz": alert.get("center_hz"),
                        "bandwidth_hz": alert.get("bandwidth_hz"),
                        "pal_conf": alert.get("pal_conf"),
                        "ntsc_conf": alert.get("ntsc_conf"),
                        "rssi": alert.get("rssi"),
                        "sensor_lat": base_lat,
                        "sensor_lon": base_lon,
                        "sensor_alt": float(sensor_alt or 0.0),
                        "lat": float(offset_lat),
                        "lon": float(offset_lon),
                        "alt": float(sensor_alt or 0.0),
                        "radius_m": float(radius_m),
                        "seen_by": seen_by,
                    }

                    if "link_instance" in alert:
                        signal["link_instance"] = alert["link_instance"]
                    if "contact_id" in alert:
                        signal["contact_id"] = alert["contact_id"]

                    if signal_manager is not None:
                        try:
                            signal_manager.add_signal(signal)
                        except Exception:
                            pass
                    if mqtt_sink is not None:
                        try:
                            mqtt_sink.publish_signal(signal)
                        except Exception:
                            pass

                    # RF presence only refreshes a prior track. Never promote
                    # a signal using the receiver's position.
                    net_id = alert.get("net_id")
                    link_id = alert.get("link_id")
                    has_mav = alert.get("has_mavlink") is True
                    rf_drone_id = _rf_drone_id(alert)
                    tracked = False
                    if drone_manager is not None and rf_drone_id is not None and not has_mav:
                        # Presence-only signal (no decoded GPS) for a link that
                        # a prior position update already elevated.
                        # Refresh last_update_time so the drone stays
                        # inside inactivity_timeout while RF is present,
                        # but do not overwrite the last known drone-GPS
                        # position with the receiver's position.
                        tracked = _is_tracked(drone_manager.touch, rf_drone_id)
                    if drone_manager is not None and rf_drone_id is not None and has_mav:
                        try:
                            from core.drone import Drone
                            drone_id = rf_drone_id

                            # Position: drone GPS if MAVLink, else receiver
                            drone_lat = float(alert.get("sensor_lat") or 0)
                            drone_lon = float(alert.get("sensor_lon") or 0)
                            drone_alt = float(alert.get("sensor_alt") or 0)

                            if drone_lat == 0 and drone_lon == 0:
                                # No position available at all -- skip
                                raise ValueError("No position")

                            baud = alert.get("baud_rate")
                            if net_id is not None:
                                desc_parts = [f"Net ID {net_id}"]
                                if baud:
                                    desc_parts.append(f"{int(baud)//1000}k")
                            else:
                                desc_parts = [f"Link {int(link_id):04X}"]
                            if has_mav:
                                desc_parts.append("MAVLink")
                            description = alert.get("self_id") or " ".join(desc_parts)

                            drone_speed = alert.get("speed") or 0.0
                            drone_vspeed = alert.get("vert_speed") or 0.0
                            drone_height = alert.get("height_agl") or 0.0
                            drone = Drone(
                                id=drone_id,
                                lat=drone_lat,
                                lon=drone_lon,
                                speed=float(drone_speed),
                                vspeed=float(drone_vspeed),
                                alt=drone_alt,
                                height=float(drone_height),
                                pilot_lat=0.0,
                                pilot_lon=0.0,
                                description=description,
                                mac="",
                                rssi=int(alert.get("rssi") or 0),
                                transport=signal_type or "ISM-FHSS",
                                freq=float(alert.get("center_hz") or 0) / 1e6,
                                direction=float(alert.get("direction") or 0),
                                # When this position arrived. Without it, sinks
                                # cannot tell a new MAVLink fix from the manager's
                                # timer re-dispatch of the last one.
                                observed_at=now,
                                seen_by=seen_by,
                            )
                            # Its CoT reports how old the held position is.
                            drone.rf_link = True
                            drone_manager.update_or_add_drone(drone_id, drone)
                            logger.info("Tracked %s at %.5f, %.5f%s",
                                       drone_id, drone_lat, drone_lon,
                                       " (MAVLink)" if has_mav else " (RF only)")
                        except Exception as e:
                            logger.debug("Drone dict update skipped: %s", e)
                        tracked = _is_tracked(getattr(drone_manager, "has_drone", None), rf_drone_id)

                    # A link shown as a drone gets no second map marker at the
                    # kit; the marker returns if the drone times out while the
                    # link is still heard. API and MQTT records are unchanged.
                    if not tracked:
                        try:
                            cot = _build_cot(
                                signal,
                                float(offset_lat),
                                float(offset_lon),
                                float(sensor_alt or 0.0),
                                stale_s,
                                radius_m,
                                seen_by,
                            )
                            logger.debug("FPV signal CoT XML: %s", cot.decode("utf-8", errors="ignore"))
                            cot_messenger.send_cot(cot)
                        except Exception as e:
                            logger.debug("FPV signal CoT send failed: %s", e)

                except Exception as e:
                    logger.warning("FPV signal ingest error; skipping message: %s", e)
        except Exception as e:
            logger.exception("FATAL: FPV signal worker crashed with unexpected exception: %s", e)
        finally:
            socket.close(0)
            context.term()

    thread = threading.Thread(target=worker, name="fpv-signal-worker", daemon=True)
    thread.start()
    return thread, stop_event
