"""Synthetic signal positions through the real ingest worker."""
import time
from queue import Queue
from types import SimpleNamespace
from xml.etree import ElementTree as ET

import pytest

zmq = pytest.importorskip("zmq")
from core import DroneManager
from ingest import signal_ingest as ingest


def position(stamp, **changes):
    fix = dict(verified=True, observed_at_ms=stamp, latitude=3.1, longitude=-4.1,
               altitude_m=83, speed_mps=10, course_deg=90)
    fix.update(changes)
    return fix


def message(fix=None, number=0x1234, **changes):
    name = f"MLRS-LINK-{number:04X}"
    info = dict(source="mlrs_confirm", signal_type="lora_css", link_id=number)
    info.update(center_hz=915000000, alert=True, has_mavlink=False)
    if fix is not None:
        info["reported_position"] = fix
    info.update(changes)
    return [{"Basic ID": {"id": name}},
            {"Location/Vector Message": {"latitude": "1.5", "longitude": "2.5",
                                         "geodetic_altitude": "21 m"}},
            {"Signal Info": info}]


def test_no_conflicting_positions():
    assert "reported_position" not in ingest._parse_fpv_alert(message())
    for change in (dict(has_mavlink=True), dict(has_mavlink=0), dict(alert=1),
                   dict(crc_repaired=True), dict(contact_id="other")):
        assert ingest._parse_fpv_alert(message(position(10000), **change)) is None
    assert ingest._parse_fpv_alert(message() + message(position(10000))) is None
    assert ingest._parse_fpv_alert(message(position(10000)) + message()) is None


@pytest.mark.parametrize("changes", [
    dict(verified=False), dict(verified=1), dict(latitude=True), dict(longitude="1"),
    dict(latitude=0, longitude=0), dict(latitude=91), dict(longitude=-181),
    dict(observed_at_ms=4999), dict(observed_at_ms=10001), dict(observed_at_ms=True),
    dict(altitude_m=float("nan")), dict(speed_mps=-1), dict(course_deg=360),
    dict(latitude=float("inf")), dict(speed_mps=10**500),
    dict(observed_at_ms=None), dict(altitude_m=None),
])
def test_invalid_report(changes):
    alert = ingest._parse_fpv_alert(message(position(10000, **changes)))
    assert ingest._reported_drone(alert, 10, None) is None


@pytest.mark.parametrize("changes", [
    dict(source="energy"), dict(source="unknown_confirm"), dict(net_id=2),
    dict(link_id=None), dict(link_id=True), dict(link_id=65536),
    dict(link_id=0x1235), dict(source="other_confirm"), dict(signal_type="other"),
    dict(rssi=False), dict(rssi=float("nan")), dict(center_hz=-1),
])
def test_wrong_identity(changes):
    alert = ingest._parse_fpv_alert(message(position(10000), **changes))
    assert ingest._reported_drone(alert, 10, None) is None


@pytest.mark.parametrize("interval", [0, 60])
def test_position_and_receiver_stay_separate(interval):
    dm = DroneManager(max_unverified_drones=8)
    records, sent = [], Queue()
    with zmq.Context() as ctx, ctx.socket(zmq.XPUB) as pub:
        pub.setsockopt(zmq.LINGER, 0)
        port = pub.bind_to_random_port("tcp://127.0.0.1")
        thread, stop = ingest.start_signal_worker(
            zmq_host="127.0.0.1", zmq_port=port, min_send_interval=interval,
            signal_manager=SimpleNamespace(add_signal=records.append),
            cot_messenger=SimpleNamespace(send_cot=sent.put), drone_manager=dm,
        )
        try:
            assert pub.poll(3000) and pub.recv() == b"\x01"
            stamp = int(time.time() * 1000) - 2000
            pub.send_json(message())
            marker = ET.fromstring(sent.get(timeout=3))
            assert marker.get("uid") == "lora_css-link-1234" and not dm.drone_dict
            pub.send_json(message(position(stamp)))
            pub.send_json(message(position(stamp+1000, latitude=3.2, course_deg=23.45)))
            pub.send_json(message(position(stamp, latitude=3.3)))  # older
            pub.send_json(message(position(stamp+1000, latitude=3.4)))  # duplicate
            pub.send_json(message(position(stamp+1500, verified=False)))
            pub.send_json(message())  # receiver location must never replace a fix
            second = message(position(stamp, longitude=5.8), number=9)
            del second[1]  # another track without a receiver fix
            pub.send_json(second)
            pub.send_json(message(number=99))  # ordered end marker
            assert ET.fromstring(sent.get(timeout=3)).get("uid") == "lora_css-link-0063"
        finally:
            stop.set()
            thread.join(timeout=3)
    assert not thread.is_alive() and sent.empty()
    assert set(dm.drone_dict) == {"drone-MLRS-LINK-1234", "drone-MLRS-LINK-0009"}
    assert dm.drone_dict["drone-MLRS-LINK-0009"].lon == 5.8
    d = dm.drone_dict["drone-MLRS-LINK-1234"]
    assert (d.lat, d.lon, d.alt, d.speed) == (3.2, -4.1, 83, 10.0)
    assert d.observed_at == (stamp+1000)/1000 and d.rf_link
    assert d.id in dm.unverified_drones and not dm.verified_drones
    assert all((r["sensor_lat"], r["sensor_lon"]) == (1.5, 2.5) for r in records)
    assert len(records) == (5 if interval == 0 else 2)
    cot = ET.fromstring(d.to_cot_xml(60))
    assert "PositionAge:" in cot.findtext("detail/remarks")
    assert "RSSI: N/A" in cot.findtext("detail/remarks")
    assert float(cot.find("detail/track").get("course")) == 23.45
    assert float(cot.find("point").get("lat")) == 3.2
    assert "MAVLink" not in d.description
