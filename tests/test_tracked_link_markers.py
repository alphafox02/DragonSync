"""A link elevated to a drone: one map marker, and an honest position age.

Covers the CoT side only. The /signals API record and the MQTT signal and
drone payloads must be unchanged by this behaviour, and are asserted so.
"""

import json
import time

import pytest
from lxml import etree

zmq = pytest.importorskip("zmq")

from core import DroneManager
from core.drone import Drone
from ingest import signal_ingest
from utils.cot_builder import build_drone_cot


# ---- Drone CoT: circle and age ---------------------------------------------

def _drone(**kw):
    d = Drone(id="drone-900FHSS-NETID-25", lat=1.5, lon=2.5, speed=kw.pop("speed", 0.0),
              vspeed=0.0, alt=100.0, height=0.0, pilot_lat=0.0, pilot_lon=0.0,
              description="Net ID 25", mac="", rssi=-60,
              observed_at=kw.pop("observed_at", None))
    for k, v in kw.items():
        setattr(d, k, v)
    return d


def _point_and_remarks(xml_bytes):
    root = etree.fromstring(xml_bytes)
    return root.find("point"), root.find("detail/remarks").text


def test_other_drones_keep_the_fixed_circle_and_remarks():
    d = _drone(observed_at=time.time() - 40)          # no rf_link: e.g. Remote ID
    point, remarks = _point_and_remarks(build_drone_cot(d, 60))
    assert point.get("ce") == "35.0"
    assert "PositionAge" not in remarks


def test_held_link_position_grows_at_the_speed_floor():
    d = _drone(observed_at=time.time() - 40, rf_link=True)
    point, remarks = _point_and_remarks(build_drone_cot(d, 60))
    assert 430.0 <= float(point.get("ce")) <= 446.0   # 35 + 40 s * 10 m/s
    assert remarks.endswith("PositionAge: 40s") or remarks.endswith("PositionAge: 41s")


def test_held_link_position_grows_at_reported_speed_and_is_capped():
    d = _drone(observed_at=time.time() - 10, rf_link=True, speed=20.0)
    point, _ = _point_and_remarks(build_drone_cot(d, 60))
    assert 230.0 <= float(point.get("ce")) <= 260.0   # 35 + 10 s * 20 m/s
    d = _drone(observed_at=time.time() - 3600, rf_link=True, speed=50.0)
    point, _ = _point_and_remarks(build_drone_cot(d, 60))
    assert float(point.get("ce")) == 5000.0


def test_fresh_link_fix_keeps_the_base_circle():
    d = _drone(observed_at=time.time(), rf_link=True)
    point, remarks = _point_and_remarks(build_drone_cot(d, 60))
    assert 35.0 <= float(point.get("ce")) <= 50.0
    assert "PositionAge: 0s" in remarks or "PositionAge: 1s" in remarks


def test_link_without_a_fix_time_keeps_the_base_circle():
    d = _drone(observed_at=None, rf_link=True)
    point, remarks = _point_and_remarks(build_drone_cot(d, 60))
    assert point.get("ce") == "35.0"
    assert "PositionAge" not in remarks


def test_bad_speed_does_not_break_the_cot():
    d = _drone(observed_at=time.time() - 5, rf_link=True)
    d.speed = float("nan")
    point, _ = _point_and_remarks(build_drone_cot(d, 60))
    assert 80.0 <= float(point.get("ce")) <= 100.0


# ---- Worker: one marker per link --------------------------------------------

class _Messenger:
    def __init__(self):
        self.sent = []

    def send_cot(self, cot):
        self.sent.append(cot)

    def signal_uids(self):
        uids = []
        for c in self.sent:
            root = etree.fromstring(c)
            if root.get("type") == "b-m-p-s-s":
                uids.append(root.get("uid"))
        return uids


class _Signals:
    def __init__(self):
        self.signals = []

    def add_signal(self, s):
        self.signals.append(s)


class _Mqtt:
    def __init__(self):
        self.signals = []

    def publish_signal(self, s):
        self.signals.append(s)


def _sik(source, has_mav, lat=1.5):
    return [{
        "Basic ID": {"id": "900FHSS-NETID-25", "description": "SiK"},
        "Location/Vector Message": {"latitude": lat, "longitude": 2.5,
                                    "geodetic_altitude": "100.0 m"},
        "Self-ID Message": {"text": "RF contact Net ID 25"},
        "Signal Info": {"source": source, "signal_type": "gfsk_fhss",
                        "center_hz": 915000000, "net_id": 25, "baud_rate": 64000,
                        "rssi": -50.0, "has_mavlink": has_mav},
    }]


class _Run:
    """Drive the real worker over a real socket; send() waits for each record."""

    def __init__(self, port, drone_manager):
        self.ctx = zmq.Context()
        self.pub = self.ctx.socket(zmq.PUB)
        self.pub.bind(f"tcp://127.0.0.1:{port}")
        self.cot, self.api, self.mqtt = _Messenger(), _Signals(), _Mqtt()
        self.thread, self.stop = signal_ingest.start_signal_worker(
            zmq_host="127.0.0.1", zmq_port=port, cot_messenger=self.cot,
            signal_manager=self.api, mqtt_sink=self.mqtt,
            drone_manager=drone_manager, min_send_interval=0.0,
        )
        time.sleep(0.4)

    def send(self, msg):
        want = len(self.api.signals) + 1
        self.pub.send_string(json.dumps(msg))
        deadline = time.time() + 3.0
        while time.time() < deadline and len(self.api.signals) < want:
            time.sleep(0.02)
        time.sleep(0.05)  # the CoT decision follows the API record

    def close(self):
        self.stop.set()
        self.thread.join(timeout=3.0)
        self.pub.close(0)
        self.ctx.term()


def _manager():
    return DroneManager(max_drones=5, rate_limit=0.0, inactivity_timeout=60.0,
                        cot_messenger=None, extra_sinks=[])


def test_link_marker_follows_drone_state():
    dm = _manager()
    r = _Run(5581, dm)
    try:
        r.send(_sik("sik_confirm", False))       # heard, no fix yet: marker
        assert r.cot.signal_uids() == ["gfsk_fhss-netid-25"]

        r.send(_sik("sik_reasm", True))          # first fix: now a drone
        assert dm.has_drone("drone-900FHSS-NETID-25")
        assert len(r.cot.signal_uids()) == 1     # no second marker

        r.send(_sik("sik_confirm", False))       # heard, fix held: still none
        assert len(r.cot.signal_uids()) == 1

        drone = dm.drone_dict["drone-900FHSS-NETID-25"]
        assert drone.rf_link is True
        assert "PositionAge:" in etree.fromstring(drone.to_cot_xml(60)).find(
            "detail/remarks").text

        with dm._lock:                           # drone times out, link still heard
            dm.drone_dict.pop("drone-900FHSS-NETID-25")
            dm.drones.remove("drone-900FHSS-NETID-25")
        r.send(_sik("sik_confirm", False))
        assert len(r.cot.signal_uids()) == 2     # marker is back

        # Every message still reached the API and MQTT records.
        assert len(r.api.signals) == 4
        assert len(r.mqtt.signals) == 4
    finally:
        r.close()


def test_presence_only_links_and_untracked_contacts_keep_their_marker():
    r = _Run(5582, _manager())
    try:
        r.send(_sik("sik_confirm", False))
        r.send(_sik("sik_confirm", False))
        assert len(r.cot.signal_uids()) == 2
    finally:
        r.close()


def test_a_manager_without_the_lookup_keeps_the_marker():
    class _Bare:
        def __init__(self):
            self.drone_dict = {}

        def touch(self, _id):
            raise RuntimeError("boom")

        def update_or_add_drone(self, _id, _d):
            pass

    r = _Run(5583, _Bare())
    try:
        r.send(_sik("sik_confirm", False))
        r.send(_sik("sik_reasm", True))
        assert len(r.cot.signal_uids()) == 2
    finally:
        r.close()
