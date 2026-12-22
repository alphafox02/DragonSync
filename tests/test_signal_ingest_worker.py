"""End-to-end test of the signal ingest worker loop.

The other ingest tests exercise _parse_fpv_alert and the allow-list
constants directly. Nothing drove the worker loop itself, which is where
the signal record is assembled and handed to the sinks - so a record built
from a name bound later in the loop passed every test while, at runtime,
dropping the first alert and giving later ones the previous alert's Net ID.

This drives the real worker over a real ZMQ socket with stub sinks.
"""

import json
import threading
import time

import pytest

zmq = pytest.importorskip("zmq")

from ingest import signal_ingest


class _StubMessenger:
    def __init__(self):
        self.sent = []

    def send_cot(self, cot):
        self.sent.append(cot)


class _StubSignalManager:
    def __init__(self):
        self.signals = []

    def add_signal(self, signal):
        self.signals.append(signal)


def _sik_alert(net_id, source="sik_confirm", chip_family="type-a",
               snr_db=None, noise_floor_db=None):
    a = [{
        "Basic ID": {"id": f"900FHSS-NETID-{net_id}", "description": "SiK"},
        "Location/Vector Message": {
            "latitude": 33.5257, "longitude": -82.2204,
            "geodetic_altitude": "100.0 m",
        },
        "Self-ID Message": {"text": f"RF contact Net ID {net_id}"},
        "Signal Info": {
            "source": source,
            "signal_type": "gfsk_fhss",
            "center_hz": 915000000,
            "net_id": net_id,
            "baud_rate": 64000,
            "rssi": -12.5,
            "chip_family": chip_family,
            "has_mavlink": False,
        },
    }]
    if snr_db is not None:
        a[0]["Signal Info"]["snr_db"] = snr_db
    if noise_floor_db is not None:
        a[0]["Signal Info"]["noise_floor_db"] = noise_floor_db
    return a


def _run_worker_with(alerts, port=5599):
    """Publish alerts to a real socket and collect what the worker records."""
    ctx = zmq.Context()
    pub = ctx.socket(zmq.PUB)
    pub.bind(f"tcp://127.0.0.1:{port}")

    messenger = _StubMessenger()
    manager = _StubSignalManager()
    thread, stop = signal_ingest.start_signal_worker(
        zmq_host="127.0.0.1", zmq_port=port,
        cot_messenger=messenger, signal_manager=manager,
        min_send_interval=0.0,
    )
    try:
        time.sleep(0.4)  # let SUB connect before PUB sends
        for a in alerts:
            pub.send_string(json.dumps(a))
            time.sleep(0.15)
        deadline = time.time() + 3.0
        while time.time() < deadline and len(manager.signals) < len(alerts):
            time.sleep(0.05)
    finally:
        stop.set()
        thread.join(timeout=3.0)
        pub.close(0)
        ctx.term()
    return manager.signals


def test_worker_records_the_first_alert():
    """Regression: the first alert was lost when the record referenced a
    name the loop had not bound yet."""
    signals = _run_worker_with([_sik_alert(25)])
    assert len(signals) == 1
    assert signals[0]["net_id"] == 25


def test_each_alert_keeps_its_own_net_id():
    """Regression: a record built from a stale loop variable gave the
    second alert the first alert's Net ID."""
    signals = _run_worker_with([_sik_alert(25), _sik_alert(77)], port=5600)
    assert [s["net_id"] for s in signals] == [25, 77]


def test_worker_records_callsign_and_chip_family():
    signals = _run_worker_with([_sik_alert(77, chip_family="type-b")], port=5601)
    assert signals[0]["callsign"] == "900FHSS-NETID-77"
    assert signals[0]["chip_family"] == "type-b"
    assert signals[0]["source"] == "sik_confirm"


# ---- signal quality survives the worker ---------------------------------

def test_snr_and_floor_reach_the_record():
    signals = _run_worker_with(
        [_sik_alert(25, snr_db=30.6, noise_floor_db=-28.7)], port=5602)
    assert signals[0]["snr_db"] == 30.6
    assert signals[0]["noise_floor_db"] == -28.7


def test_absent_snr_stays_absent_rather_than_zero():
    """The sensor omits these when it has no measurement. Zero is a real
    SNR, so an absent one must not arrive as 0.0."""
    signals = _run_worker_with([_sik_alert(25)], port=5603)
    assert signals[0]["snr_db"] is None
    assert signals[0]["noise_floor_db"] is None


def test_zero_snr_is_preserved():
    """A signal sitting at the noise floor is a real reading."""
    signals = _run_worker_with([_sik_alert(25, snr_db=0.0)], port=5604)
    assert signals[0]["snr_db"] == 0.0


def test_elevated_rf_drone_carries_an_advancing_observation_time():
    """A SiK MAVLink position elevates the link to a drone. Each new fix
    must carry its own arrival time, or sinks that forward only new
    observations would treat every later fix as a repeat of the first."""
    from core import DroneManager

    def reasm(lat):
        a = _sik_alert(31, source="sik_reasm")
        a[0]["Signal Info"]["has_mavlink"] = True
        a[0]["Signal Info"]["sensor_lat"] = lat
        a[0]["Signal Info"]["sensor_lon"] = 2.5
        a[0]["Location/Vector Message"]["latitude"] = lat
        a[0]["Location/Vector Message"]["longitude"] = 2.5
        return a

    ctx = zmq.Context()
    pub = ctx.socket(zmq.PUB)
    pub.bind("tcp://127.0.0.1:5597")
    dm = DroneManager(max_drones=5, rate_limit=0.0, inactivity_timeout=60.0,
                      cot_messenger=None, extra_sinks=[])
    thread, stop = signal_ingest.start_signal_worker(
        zmq_host="127.0.0.1", zmq_port=5597,
        cot_messenger=_StubMessenger(), signal_manager=_StubSignalManager(),
        drone_manager=dm, min_send_interval=0.0,
        seen_by_provider=lambda: "wardragon-TEST1",
    )
    seen = []
    try:
        time.sleep(0.4)
        for lat in (1.50, 1.51):
            pub.send_string(json.dumps(reasm(lat)))
            deadline = time.time() + 3.0
            while time.time() < deadline:
                drones = list(dm.drone_dict.values())
                if drones and drones[0].lat == lat:
                    seen.append(drones[0].observed_at)
                    break
                time.sleep(0.05)
            time.sleep(0.2)
    finally:
        stop.set()
        thread.join(timeout=3.0)
        pub.close(0)
        ctx.term()

    assert len(seen) == 2, "drone was not elevated / updated"
    assert seen[0] is not None and seen[1] is not None
    assert seen[1] > seen[0]
    # multi-kit consumers attribute the drone by seen_by
    assert list(dm.drone_dict.values())[0].seen_by == "wardragon-TEST1"


def _flagged_alert(source="example_candidate", alert=True, center_hz=915000000):
    """A presence-only alert from a source the allow-list does not name."""
    return [{
        "Basic ID": {"id_type": "Signal", "id": "example-915.000MHz",
                     "description": "RF Candidate"},
        "Location/Vector Message": {"latitude": 33.5257, "longitude": -82.2204,
                                    "geodetic_altitude": 100.0},
        "Self-ID Message": {"text": f"RF Candidate ({source})"},
        "Frequency Message": {"frequency": center_hz},
        "Signal Info": {"source": source, "signal_type": "example",
                        "center_hz": center_hz, "bandwidth_hz": 9e6,
                        "rssi": -60.0, "alert": alert},
    }]


def test_flagged_unlisted_source_reaches_the_sinks():
    signals = _run_worker_with([_flagged_alert()], port=5591)
    assert len(signals) == 1
    s = signals[0]
    assert s["source"] == "example_candidate"
    assert s["signal_type"] == "example"
    assert s["callsign"] == "example-915.000MHz"


def test_unflagged_unlisted_source_is_dropped():
    msg = _flagged_alert()
    del msg[0]["Signal Info"]["alert"]
    assert _run_worker_with([msg], port=5592) == []
    assert _run_worker_with([_flagged_alert(alert=False)], port=5593) == []


def test_non_boolean_flag_is_dropped():
    assert _run_worker_with([_flagged_alert(alert="true")], port=5594) == []
    assert _run_worker_with([_flagged_alert(alert=1)], port=5595) == []


def test_flag_does_not_admit_ignored_or_empty_sources():
    assert _run_worker_with([_flagged_alert(source="energy")], port=5596) == []
    assert _run_worker_with([_flagged_alert(source="")], port=5590) == []


def test_flagged_presence_alert_never_becomes_a_drone():
    """No net_id/link_id and no MAVLink: it stays a signal, never a drone."""
    from core import DroneManager

    ctx = zmq.Context()
    pub = ctx.socket(zmq.PUB)
    pub.bind("tcp://127.0.0.1:5589")
    dm = DroneManager(max_drones=5, rate_limit=0.0, inactivity_timeout=60.0,
                      cot_messenger=None, extra_sinks=[])
    manager = _StubSignalManager()
    thread, stop = signal_ingest.start_signal_worker(
        zmq_host="127.0.0.1", zmq_port=5589,
        cot_messenger=_StubMessenger(), signal_manager=manager,
        drone_manager=dm, min_send_interval=0.0,
    )
    try:
        time.sleep(0.4)
        pub.send_string(json.dumps(_flagged_alert()))
        deadline = time.time() + 3.0
        while time.time() < deadline and not manager.signals:
            time.sleep(0.05)
    finally:
        stop.set()
        thread.join(timeout=3.0)
        pub.close(0)
        ctx.term()

    assert len(manager.signals) == 1
    assert len(dm.drone_dict) == 0
