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

import argparse
import json
import psutil
import subprocess
import time
import zmq
import signal
import sys
import uuid
import os  # Import os module
import re
from typing import Optional
from gps import gps, WATCH_ENABLE, WATCH_NEWSTYLE

import configparser  # Added for gps.ini support

STATIC_GPS = {'lat': None, 'lon': None, 'alt': None}

# --- HOT-RELOAD gps.ini ---
GPS_INI_PATH = None
GPS_INI_MTIME = None
# --------------------------

# --- small helper to centralize gps.ini lookup (used by loader & hot-reload) ---
def _locate_gps_ini():
    """Return the first existing gps.ini path to use, or None."""
    # Prefer /etc/gps.ini, else alongside this script
    candidates = ['/etc/gps.ini', os.path.join(os.path.dirname(os.path.abspath(__file__)), 'gps.ini')]
    for p in candidates:
        if os.path.isfile(p):
            return p
    return None
# -------------------------------------------------------------------------------

def load_gps_ini():
    """Read static GPS settings from gps.ini if present and enabled."""
    gps_ini = _locate_gps_ini()
    if not gps_ini:
        return None
    config = configparser.ConfigParser()
    config.read(gps_ini)
    section = 'gps'
    if section not in config:
        return None
    try:
        if config.get(section, 'use_static_gps').strip().lower() == 'true':
            lat = config.getfloat(section, 'static_lat')
            lon = config.getfloat(section, 'static_lon')
            try:
                alt = config.getfloat(section, 'static_alt')
            except Exception:
                alt = None
            return {'lat': lat, 'lon': lon, 'alt': alt}
    except Exception:
        return None
    return None

def get_gps_data(debug=False):
    """Retrieve GPS data from gpsd if available; fall back to static values.

    If static GPS is configured, use it immediately without attempting gpsd.
    This avoids blocking when gpsd is running but has no fix.
    """
    # If static GPS is configured, use it immediately - don't block on gpsd
    if STATIC_GPS['lat'] is not None and STATIC_GPS['lon'] is not None:
        if debug:
            print(f"Using static GPS: {STATIC_GPS}")
        return {
            'latitude': STATIC_GPS['lat'],
            'longitude': STATIC_GPS['lon'],
            'altitude': STATIC_GPS['alt'] if STATIC_GPS['alt'] is not None else 'N/A',
            'speed': 'N/A',
            'track': 'N/A',
            'gps_fix': False,
            'time_source': 'static'
        }

    # No static GPS configured - try gpsd
    try:
        gpsd = gps(mode=WATCH_ENABLE | WATCH_NEWSTYLE)
        gpsd.sock.settimeout(5)

        if debug:
            print("Waiting for GPS data...")

        report = gpsd.next()
        while report['class'] != 'TPV':
            report = gpsd.next()

        gps_info = {
            'latitude': getattr(report, 'lat', 'N/A'),
            'longitude': getattr(report, 'lon', 'N/A'),
            'altitude': getattr(report, 'alt', 'N/A'),
            # height above the ellipsoid; 'altitude' is above sea level
            'altitude_hae': getattr(report, 'altHAE', 'N/A'),
            'speed': getattr(report, 'speed', 'N/A'),
            'track': getattr(report, 'track', 'N/A'),
            'gps_fix': getattr(report, 'mode', 1) >= 2,
            'time_utc': getattr(report, 'time', None),
            'time_source': 'gpsd',
        }
        if debug:
            print(f"Received GPS data: {gps_info}")
        return gps_info

    except KeyError as e:
        if debug:
            print(f"Missing GPS data key: {e}")
    except StopIteration:
        if debug:
            print("No GPS data available.")
    except Exception as e:
        if debug:
            print(f"Error connecting to gpsd: {e}")

    return {
        'latitude': 'N/A',
        'longitude': 'N/A',
        'altitude': 'N/A',
        'speed': 'N/A',
        'track': 'N/A',
        'gps_fix': False,
        'time_source': 'unknown'
    }


KIT_ID_CACHE_DIR = "/var/lib/wardragon"
KIT_ID_CACHE_PATH = os.path.join(KIT_ID_CACHE_DIR, "kit-id")

# Operator-set kit id suffix. Wins over dmidecode when present and valid.
# The `wardragon-` prefix is applied downstream and is not overridable.
KIT_ID_OVERRIDE_PATH = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "kit-id-override"
)
_KIT_ID_OVERRIDE_RE = re.compile(r"^[A-Za-z0-9._-]{1,32}$")


def _persist_kit_id_cache(serial_number, debug=False):
    """Atomically persist the resolved kit serial to a fast-read cache file.

    Read by DragonSync at startup to avoid waiting for the first ZMQ status
    cycle (which can be 30+ seconds on cold boot due to dmidecode latency).

    Failures are non-fatal and logged at debug only; the ZMQ status path
    remains the canonical runtime source of the kit serial.
    """
    if not serial_number or not isinstance(serial_number, str):
        return
    # Skip rewrite if value unchanged — avoids pointless disk wear (~once per status cycle).
    try:
        with open(KIT_ID_CACHE_PATH, "r") as existing:
            if existing.read().strip() == serial_number:
                return
    except (OSError, IOError):
        pass  # Cache missing or unreadable; fall through to write.

    tmp_path = KIT_ID_CACHE_PATH + ".tmp"
    try:
        os.makedirs(KIT_ID_CACHE_DIR, exist_ok=True)
        with open(tmp_path, "w") as f:
            f.write(serial_number + "\n")
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_path, 0o644)  # world-readable; DragonSync may run as a different user
        os.replace(tmp_path, KIT_ID_CACHE_PATH)  # atomic on POSIX
        if debug:
            print(f"[kit-id-cache] persisted {KIT_ID_CACHE_PATH}: {serial_number}")
    except Exception as e:
        # Try to clean up tmp if it was created
        try:
            os.unlink(tmp_path)
        except Exception:
            pass
        if debug:
            print(f"[kit-id-cache] write failed (non-fatal): {e}")


def _read_kit_id_override(debug=False):
    """Return a validated operator override, or None to fall through to dmidecode."""
    try:
        with open(KIT_ID_OVERRIDE_PATH, "r") as f:
            candidate = f.read().strip()
    except FileNotFoundError:
        return None
    except Exception as e:
        if debug:
            print(f"[kit-id-override] unreadable {KIT_ID_OVERRIDE_PATH}: {e}")
        return None
    if not candidate:
        return None
    if not _KIT_ID_OVERRIDE_RE.match(candidate):
        print(
            f"[kit-id-override] rejected {candidate!r}: must match "
            f"{_KIT_ID_OVERRIDE_RE.pattern}; falling back to dmidecode",
            flush=True,
        )
        return None
    if debug:
        print(f"[kit-id-override] using {candidate!r} from {KIT_ID_OVERRIDE_PATH}")
    return candidate


def get_serial_number(debug=False):
    """Retrieve the system's serial number or MAC address as a unique identifier."""
    override = _read_kit_id_override(debug=debug)
    if override:
        return override

    invalid_serials = [
        'N/A', 'Default string', 'To be filled by O.E.M.', 'None',
        'Not Specified', 'Unknown', ''
    ]
    try:
        result = subprocess.run(
            ['sudo', 'dmidecode', '-t', 'system'],
            capture_output=True, text=True, check=True, timeout=10
        )
        output = result.stdout
        serial_number = None
        for line in output.split('\n'):
            if 'Serial Number:' in line:
                serial_number = line.split(':')[-1].strip()
                break

        if serial_number and serial_number not in invalid_serials:
            if debug:
                print(f"Using serial number: {serial_number}")
            return serial_number

    except subprocess.CalledProcessError as e:
        if debug:
            print(f"Error retrieving serial number: {e}")
    except Exception as e:
        if debug:
            print(f"Unexpected error retrieving serial number: {e}")

    # If serial number is invalid or not found, fall back to a MAC address.
    # The MAC must be deterministic across boots: psutil's dict iteration order
    # depends on kernel interface enumeration, which can flip eth0/eth1 between
    # boots (USB Ethernet timing, systemd-networkd renaming, hotplug order, etc.).
    # We pin a strict priority: onboard "eth0" first, then sorted eth/en/wlan.
    try:
        addrs_by_iface = psutil.net_if_addrs()

        def _mac_for(iface: str) -> Optional[str]:
            for addr in addrs_by_iface.get(iface, []):
                if addr.family == psutil.AF_LINK:
                    mac = addr.address.replace(':', '').lower()
                    if mac and mac != '000000000000':
                        return mac
            return None

        # Tier 1: explicit preferred interface — the Pi5 onboard NIC and most
        # SBCs/laptops expose this name. Burned-in hardware MAC, stable.
        mac_address = _mac_for("eth0")
        if mac_address:
            if debug:
                print(f"Using MAC address from interface eth0 as UID: {mac_address}")
            return mac_address

        # Tier 2: sorted fallback across remaining eth/en/wlan interfaces.
        # Priority by prefix (eth < en < wlan), then alphabetical within prefix
        # (eth1 < eth2 < eth10 by natural string order works for typical naming).
        prefix_priority = ("eth", "en", "wlan")
        candidates = sorted(
            (iface for iface in addrs_by_iface
             if iface != "eth0" and iface.startswith(prefix_priority)),
            key=lambda i: (
                next((idx for idx, p in enumerate(prefix_priority) if i.startswith(p)), 99),
                i,
            ),
        )
        for iface in candidates:
            mac_address = _mac_for(iface)
            if mac_address:
                if debug:
                    print(f"Using MAC address from interface {iface} as UID: {mac_address}")
                return mac_address
        # If no MAC address found, generate UUID and store it
        uid_file = '/var/tmp/system_uid.txt'
        if os.path.exists(uid_file):
            with open(uid_file, 'r') as f:
                saved_uuid = f.read().strip()
                if debug:
                    print(f"Using saved UUID: {saved_uuid}")
                return saved_uuid
        else:
            generated_uuid = str(uuid.uuid4())
            with open(uid_file, 'w') as f:
                f.write(generated_uuid)
            if debug:
                print(f"No serial number or MAC address found. Generated and saved UUID: {generated_uuid}")
            return generated_uuid
    except Exception as e:
        if debug:
            print(f"Error retrieving MAC address: {e}")
        # Generate UUID and store it
        uid_file = '/var/tmp/system_uid.txt'
        if os.path.exists(uid_file):
            with open(uid_file, 'r') as f:
                saved_uuid = f.read().strip()
                if debug:
                    print(f"Using saved UUID: {saved_uuid}")
                return saved_uuid
        else:
            generated_uuid = str(uuid.uuid4())
            with open(uid_file, 'w') as f:
                f.write(generated_uuid)
            if debug:
                print(f"Generated and saved UUID: {generated_uuid}")
            return generated_uuid


def get_cpu_temperature(debug=False):
    """Retrieve the CPU temperature using the 'sensors' command."""
    try:
        result = subprocess.run(['sensors'], capture_output=True, text=True, check=True)
        for line in result.stdout.splitlines():
            if 'Package id 0:' in line:
                temp_str = line.split('+')[1].split('°')[0].strip()
                return float(temp_str)
    except Exception as e:
        if debug:
            print(f"Error retrieving CPU temperature: {e}")
    return 'N/A'


def get_system_stats():
    """Gather system statistics using psutil."""
    return {
        'cpu_usage': psutil.cpu_percent(),
        'memory': psutil.virtual_memory()._asdict(),
        'disk': psutil.disk_usage('/')._asdict(),
        'temperature': get_cpu_temperature(),
        'uptime': time.time() - psutil.boot_time()
    }


# ------------------------------------------------------------------------
# NEW FUNCTION: Retrieve AntSDR (Pluto) temperatures using iio_attr commands
# Inspired by and code used from https://github.com/analogdevicesinc/plutosdr_scripts/blob/master/pluto_temp.sh
# ------------------------------------------------------------------------
def get_pluto_temperatures(debug=False):
    """
    Attempt to gather the Pluto (RF chip) and Zynq chip temperatures
    using iio_attr (and iio_info) commands.

    Returns a dict like:
      {
          "pluto_temp": 48.7,  # in °C
          "zynq_temp":  45.2   # in °C
      }
    or 'N/A' values if not available.
    """
    temps = {
        'pluto_temp': 'N/A',
        'zynq_temp': 'N/A'
    }

    # Helper: check if a command exists
    def tool_exists(tool):
        return subprocess.run(['which', tool], capture_output=True).returncode == 0

    # Ensure iio_info & iio_attr exist on PATH
    if not (tool_exists('iio_info') and tool_exists('iio_attr')):
        if debug:
            print("iio_info or iio_attr not found. Can't retrieve Pluto temps.")
        return temps

    try:
        # Try automatically finding a URI from iio_info -s
        uri = None
        result = subprocess.run(['iio_info', '-s'], capture_output=True, text=True, check=True)
        for line in result.stdout.strip().splitlines():
            if 'PLUTO' in line.upper():
                # Typically something like: "[usb:3.17.5] (PlutoSDR (ADALM-PLUTO))"
                parts = line.split()
                for p in parts:
                    if p.startswith('[') and p.endswith(']'):
                        uri = p.strip('[]')
                        break
                break

        # Fallback if nothing found
        if not uri:
            uri = "ip:192.168.2.1"
            if debug:
                print("No USB device found, falling back to ip:192.168.2.1")

        # Pluto (ad9361) temperature -> iio_attr -u <uri> -c ad9361-phy temp0 input
        cmd_pluto = ['iio_attr', '-u', uri, '-c', 'ad9361-phy', 'temp0', 'input']
        pluto_raw_out = subprocess.run(cmd_pluto, capture_output=True, text=True, check=True)
        pluto_raw_str = pluto_raw_out.stdout.strip().split()[-1]  # last token
        pluto_temp_c = float(pluto_raw_str) / 1000.0

        # Zynq (xadc) temperature -> raw + offset + scale
        cmd_xadc_raw    = ['iio_attr', '-u', uri, '-c', 'xadc', 'temp0', 'raw']
        cmd_xadc_offset = ['iio_attr', '-u', uri, '-c', 'xadc', 'temp0', 'offset']
        cmd_xadc_scale  = ['iio_attr', '-u', uri, '-c', 'xadc', 'temp0', 'scale']

        raw    = float(subprocess.run(cmd_xadc_raw,    capture_output=True, text=True, check=True).stdout.strip().split()[-1])
        offset = float(subprocess.run(cmd_xadc_offset, capture_output=True, text=True, check=True).stdout.strip().split()[-1])
        scale  = float(subprocess.run(cmd_xadc_scale,  capture_output=True, text=True, check=True).stdout.strip().split()[-1])

        zynq_temp_c = (raw + offset) * scale / 1000.0

        temps['pluto_temp'] = round(pluto_temp_c, 1)
        temps['zynq_temp']  = round(zynq_temp_c, 1)

        if debug:
            print(f"AntSDR/Pluto Temps -> Pluto: {temps['pluto_temp']} °C, Zynq: {temps['zynq_temp']} °C")

    except subprocess.CalledProcessError as e:
        if debug:
            print(f"Error: iio commands returned non-zero exit code: {e}")
    except Exception as e:
        if debug:
            print(f"Unexpected error reading Pluto/Zynq temps: {e}")

    return temps


def create_zmq_context(host, port):
    """Create and bind a ZMQ PUB socket."""
    context = zmq.Context()
    socket = context.socket(zmq.PUB)
    try:
        socket.bind(f"tcp://{host}:{port}")
    except zmq.ZMQError as e:
        print(f"Error binding ZMQ socket: {e}")
        sys.exit(1)  # Exit if socket binding fails
    return socket


def signal_handler(sig, frame):
    """Handle SIGINT/SIGTERM signals for graceful exit."""
    print("Exiting... Closing resources.")
    sys.exit(0)


def main(host, port, interval, debug, static_lat=None, static_lon=None, static_alt=None):
    """Main function to gather data and send it over ZMQ."""
    signal.signal(signal.SIGINT, signal_handler)
    signal.signal(signal.SIGTERM, signal_handler)

    # Determine static GPS settings
    # Priority: CLI flags > gps.ini > none
    global STATIC_GPS, GPS_INI_PATH, GPS_INI_MTIME  # --- HOT-RELOAD gps.ini ---
    cli_overrides = static_lat is not None and static_lon is not None

    if cli_overrides:
        STATIC_GPS['lat'] = static_lat
        STATIC_GPS['lon'] = static_lon
        STATIC_GPS['alt'] = static_alt
    else:
        ini_vals = load_gps_ini()
        if ini_vals and ini_vals['lat'] is not None and ini_vals['lon'] is not None:
            STATIC_GPS['lat'] = ini_vals['lat']
            STATIC_GPS['lon'] = ini_vals['lon']
            STATIC_GPS['alt'] = ini_vals['alt']

    # --- HOT-RELOAD gps.ini ---
    GPS_INI_PATH = _locate_gps_ini()
    if GPS_INI_PATH:
        try:
            GPS_INI_MTIME = os.path.getmtime(GPS_INI_PATH)
            if debug:
                print(f"[gps.ini] Watching: {GPS_INI_PATH} (mtime {GPS_INI_MTIME})")
        except Exception:
            GPS_INI_MTIME = None
    # ---------------------------

    socket = create_zmq_context(host, port) if not debug else None

    while True:
        try:
            # --- HOT-RELOAD gps.ini ---
            # Only when not overridden by CLI
            if not cli_overrides:
                # If path disappeared/reappeared, re-resolve
                if GPS_INI_PATH is None or not os.path.isfile(GPS_INI_PATH):
                    new_path = _locate_gps_ini()
                    if new_path != GPS_INI_PATH:
                        GPS_INI_PATH = new_path
                        GPS_INI_MTIME = os.path.getmtime(GPS_INI_PATH) if GPS_INI_PATH else None
                        if debug:
                            print(f"[gps.ini] Path changed: {GPS_INI_PATH}")

                if GPS_INI_PATH:
                    try:
                        current_mtime = os.path.getmtime(GPS_INI_PATH)
                        if GPS_INI_MTIME is None or current_mtime > GPS_INI_MTIME:
                            # File updated — re-read
                            new_vals = load_gps_ini()
                            if new_vals:
                                STATIC_GPS['lat'] = new_vals['lat']
                                STATIC_GPS['lon'] = new_vals['lon']
                                STATIC_GPS['alt'] = new_vals['alt']
                                if debug:
                                    print(f"[gps.ini] Reloaded static GPS: {STATIC_GPS}")
                            else:
                                # use_static_gps disabled or invalid file -> clear static
                                STATIC_GPS['lat'] = None
                                STATIC_GPS['lon'] = None
                                STATIC_GPS['alt'] = None
                                if debug:
                                    print(f"[gps.ini] Reloaded: static GPS disabled/invalid; using live GPS")
                            GPS_INI_MTIME = current_mtime
                    except Exception as e:
                        if debug:
                            print(f"[gps.ini] Reload check error: {e}")
            # ------------------------------------------------------

            serial_number = get_serial_number(debug=debug)
            # Persist resolved serial to fast-read cache for DragonSync startup.
            # Skipped automatically when value is unchanged. Failures are non-fatal.
            _persist_kit_id_cache(serial_number, debug=debug)

            data = {
                'timestamp': time.time(),
                'gps_data': get_gps_data(debug=debug),
                'serial_number': serial_number,
                'system_stats': get_system_stats(),
                # --------------------------------------------
                # Add the new temperature data to the payload
                'ant_sdr_temps': get_pluto_temperatures(debug=debug)
                # --------------------------------------------
            }
            json_data = json.dumps(data, indent=4)

            if debug:
                print(f"Debug Output:\n{json_data}")
            else:
                # Publish over ZMQ
                socket.send_string(json_data)

            time.sleep(interval)

        except zmq.ZMQError as e:
            if debug:
                print(f"ZMQ Error: {e}")
            time.sleep(5)  # Backoff before retrying

        except Exception as e:
            if debug:
                print(f"Unexpected error: {e}")
            time.sleep(5)  # Backoff before retrying


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="WarDragon System Monitor")
    parser.add_argument('--zmq_host', type=str, default='0.0.0.0', help='ZMQ Host')
    parser.add_argument('--zmq_port', type=int, default=4225, help='ZMQ Port')
    parser.add_argument('--interval', type=int, default=30, help='Update interval in seconds')
    parser.add_argument('-d', '--debug', action='store_true', help='Print JSON to terminal for debugging')
    parser.add_argument('--static-lat', type=float, help='Static latitude for fixed position (overrides GPS)')
    parser.add_argument('--static-lon', type=float, help='Static longitude for fixed position (overrides GPS)')
    parser.add_argument('--static-alt', type=float, help='Static altitude for fixed position (optional)')

    args = parser.parse_args()
    main(
        args.zmq_host,
        args.zmq_port,
        args.interval,
        args.debug,
        static_lat=args.static_lat,
        static_lon=args.static_lon,
        static_alt=args.static_alt
    )
