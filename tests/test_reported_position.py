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
    dict(observed_at_ms=None), dict(altitude_m="83"), dict(altitude_m=True),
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
    # The rejected position still counts as a link observation.
    assert len(records) == (6 if interval == 0 else 2)
    cot = ET.fromstring(d.to_cot_xml(60))
    assert "PositionAge:" in cot.findtext("detail/remarks")
    assert "RSSI: N/A" in cot.findtext("detail/remarks")
    assert float(cot.find("detail/track").get("course")) == 23.45
    assert float(cot.find("point").get("lat")) == 3.2
    assert "MAVLink" not in d.description


@pytest.mark.parametrize("missing", [dict(altitude_m=None), "drop"])
def test_unknown_altitude(missing):
    from sinks.mqtt_sink import MqttSink

    fix = position(10000)
    if missing == "drop":
        del fix["altitude_m"]
    else:
        fix.update(missing)
    drone = ingest._reported_drone(ingest._parse_fpv_alert(message(fix)), 10, None)
    assert drone.alt is None and drone.to_dict()["alt"] is None
    cot = ET.fromstring(drone.to_cot_xml(60))
    assert cot.find("point").get("hae") == "9999999.0"
    assert "Altitude: unknown;" in cot.findtext("detail/remarks")
    assert MqttSink.__new__(MqttSink)._drone_to_state(drone)["alt"] is None


def test_rejected_position_keeps_the_marker():
    records, sent = [], Queue()
    with zmq.Context() as ctx, ctx.socket(zmq.XPUB) as pub:
        pub.setsockopt(zmq.LINGER, 0)
        port = pub.bind_to_random_port("tcp://127.0.0.1")
        thread, stop = ingest.start_signal_worker(
            zmq_host="127.0.0.1", zmq_port=port, min_send_interval=0,
            signal_manager=SimpleNamespace(add_signal=records.append),
            cot_messenger=SimpleNamespace(send_cot=sent.put), drone_manager=DroneManager(),
        )
        try:
            assert pub.poll(3000) and pub.recv() == b"\x01"
            pub.send_json(message(position(int(time.time() * 1000), speed_mps=-1)))
            marker = ET.fromstring(sent.get(timeout=3))
        finally:
            stop.set()
            thread.join(timeout=3)
    assert marker.get("uid") == "lora_css-link-1234"
    assert (records[0]["sensor_lat"], records[0]["sensor_lon"]) == (1.5, 2.5)


def link_message(number, instance=None, fix=None, callsign=None):
    label = f"FPV-LINK-{number:04X}"
    info = dict(source="w_confirm", signal_type="fpv", link_id=number,
                center_hz=5805000000)
    if instance is not None:
        label += "-" + instance
        info["link_instance"] = instance
    if fix is not None:
        info.update(alert=True, has_mavlink=False, reported_position=fix)
    elif instance is None:
        return [{"Signal Info": info}]
    return [{"Basic ID": {"id": callsign or label}}, {"Signal Info": info}]


@pytest.mark.parametrize("number", [0, 0x1234, 0x10000, 0xAB1234, 0xFFFFFF])
def test_full_link_address(number):
    presence = ingest._parse_fpv_alert(link_message(number))
    report = ingest._parse_fpv_alert(link_message(number, fix=position(10000)))
    drone = ingest._reported_drone(report, 10, None)
    assert drone.id == ingest._rf_drone_id(presence) == f"drone-FPV-LINK-{number:04X}"
    assert ingest._compute_signal_uid(presence) == f"fpv-link-{number:04X}"
    assert drone.rf_link and not drone.rid_lookup_success


@pytest.mark.parametrize("changes", [
    dict(link_id=0x1000000), dict(link_id=-1), dict(link_id=True),
    dict(source="elrs_confirm"), dict(signal_type="lora_css"),
    dict(signal_type=None), dict(net_id=3), dict(has_mavlink=True),
])
def test_invalid_link_report(changes):
    msg = link_message(0xAB1234, fix=position(10000))
    msg[-1]["Signal Info"].update(changes)
    if type(changes.get("link_id")) is int:
        msg[0]["Basic ID"]["id"] = f"FPV-LINK-{changes['link_id']:04X}"
    alert = ingest._parse_fpv_alert(msg)
    assert alert is None or ingest._reported_drone(alert, 10, None) is None


@pytest.mark.parametrize("instance", ["", "A/B", "A-B", "B\n", None, True, 1, "A" * 17])
def test_bad_instance_never_falls_back_to_the_shared_address(instance):
    msg = link_message(1)
    msg[-1]["Signal Info"]["link_instance"] = instance
    assert ingest._parse_fpv_alert(msg) is None


def test_instance_matches_the_advertised_name():
    msg = link_message(1, "A", position(10000))
    msg[-1]["Signal Info"]["link_instance"] = "B"
    assert ingest._parse_fpv_alert(msg) is None
    msg[-1]["Signal Info"]["link_instance"] = "A"
    assert ingest._parse_fpv_alert(msg + link_message(1)) is None
    assert ingest._parse_fpv_alert(link_message(1) + msg) is None
    assert ingest._parse_fpv_alert(message(link_instance="A", link_id=65536)) is None


@pytest.mark.parametrize("source, family", [("mlrs_confirm", "MLRS"), ("elrs_confirm", "ELRS")])
def test_instance_does_not_change_the_address_range(source, family):
    for number in (0xFFFF, 0x10000):
        msg = message(position(10000), number=number, source=source, link_instance="A")
        name = f"{family}-LINK-{number:04X}-A"
        msg[0]["Basic ID"]["id"] = name
        alert = ingest._parse_fpv_alert(msg)
        if number == 0x10000:
            assert alert is None
        else:
            assert ingest._reported_drone(alert, 10, None).id == "drone-" + name


def test_instance_requires_one_position_authority():
    assert ingest._parse_fpv_alert(message(link_instance="A", has_mavlink=True)[1:]) is None
    assert ingest._parse_fpv_alert(message(link_instance="A", contact_id="A")[1:]) is None


def test_two_instances_keep_their_own_markers_and_positions():
    from sinks.mqtt_sink import MqttSink

    dm = DroneManager(max_unverified_drones=8)
    records, sent = [], Queue()
    with zmq.Context() as ctx, ctx.socket(zmq.XPUB) as pub:
        pub.setsockopt(zmq.LINGER, 0)
        port = pub.bind_to_random_port("tcp://127.0.0.1")
        thread, stop = ingest.start_signal_worker(
            zmq_host="127.0.0.1", zmq_port=port, min_send_interval=60,
            system_status_provider=lambda: SimpleNamespace(lat=1., lon=2., alt=3.),
            signal_manager=SimpleNamespace(add_signal=records.append),
            cot_messenger=SimpleNamespace(send_cot=sent.put), drone_manager=dm,
        )
        try:
            assert pub.poll(3000) and pub.recv() == b"\x01"
            stamp = int(time.time() * 1000) - 1000
            for tag, lat in (("A", 3.1), ("B", 3.2)):
                pub.send_json(link_message(0xAB1234, tag, callsign="Scout-" + tag))
                marker = ET.fromstring(sent.get(timeout=3))
                assert marker.get("uid") == f"fpv-link-AB1234-{tag}"
                assert marker.find("detail/contact").get("callsign") == "Scout-" + tag
                # A fix must get through during the presence cooldown.
                pub.send_json(link_message(0xAB1234, tag, position(stamp, latitude=lat), "Scout-" + tag))
            repeat = link_message(0xAB1234, "A", callsign="Scout-A")
            repeat[-1]["Signal Info"]["center_hz"] = 5745000000
            pub.send_json(repeat)
            pub.send_json(link_message(0xAB1234))  # independent unqualified observation
            assert ET.fromstring(sent.get(timeout=3)).get("uid") == "fpv-link-AB1234"
        finally:
            stop.set()
            thread.join(timeout=3)
    assert not thread.is_alive() and sent.empty()
    assert set(dm.drone_dict) == {"drone-FPV-LINK-AB1234-A", "drone-FPV-LINK-AB1234-B"}
    assert dm.drone_dict["drone-FPV-LINK-AB1234-A"].lat == 3.1
    assert dm.drone_dict["drone-FPV-LINK-AB1234-B"].lat == 3.2
    mqtt = MqttSink.__new__(MqttSink)
    states = [mqtt._signal_to_state(r) for r in records]
    assert [s.get("link_instance") for s in states] == ["A", "B", None]
    assert all(s["sensor_lat"] == 1. for s in states)

    assert [s["callsign"] for s in states[:2]] == ["Scout-A", "Scout-B"]
    for tag in ("A", "B"):
        drone = dm.drone_dict["drone-FPV-LINK-AB1234-" + tag]
        cot = ET.fromstring(drone.to_cot_xml(60))
        assert cot.get("uid") == drone.id
        assert cot.find("detail/contact").get("callsign") == "Scout-" + tag
        assert mqtt._drone_to_state(drone)["callsign"] == "Scout-" + tag
        assert drone.to_dict()["callsign"] == "Scout-" + tag


@pytest.mark.parametrize("label", [None, True, "", "a/b", "A\n", "A" * 65, "MLRS-LINK-0001-A"])
def test_invalid_instance_callsign(label):
    msg = link_message(1, "A")
    msg[0]["Basic ID"]["id"] = label
    assert ingest._parse_fpv_alert(msg) is None


def test_instance_requires_one_callsign():
    msg = link_message(1, "A")
    assert ingest._parse_fpv_alert(msg[1:]) is None
    assert ingest._parse_fpv_alert(msg + msg[:1]) is None


def test_callsign_cannot_select_or_split_a_track():
    dm = DroneManager(max_unverified_drones=8)
    for tag, label, stamp in (("A", "Scout", 9998), ("B", "Scout", 9999), ("A", "East", 10000)):
        msg = link_message(1, tag, position(stamp), label)
        alert = ingest._parse_fpv_alert(msg)
        assert dm.update_if_newer(ingest._reported_drone(alert, 10, None))
    assert {key: d.callsign for key, d in dm.drone_dict.items()} == {
        "drone-FPV-LINK-0001-A": "East", "drone-FPV-LINK-0001-B": "Scout",
    }


def test_lattice_alias_keeps_the_sensor_callsign(monkeypatch):
    from sinks import lattice_sink as lattice

    for name in ("Quaternion", "Location", "Position", "Aliases", "Ontology", "Provenance",
                 "MilView", "AlternateId", "Classification", "ClassificationInformation"):
        monkeypatch.setattr(lattice, name, SimpleNamespace, raising=False)
    entities = []
    sink = SimpleNamespace(_rate_ok=lambda _: True, source_name="test", _system_entity_id=None,
                           _req_opts=None, client=SimpleNamespace(entities=SimpleNamespace(
                               publish_entity=lambda **kw: entities.append(kw))))
    msg = link_message(1, "A", position(10000), "Scout-7")
    drone = ingest._reported_drone(ingest._parse_fpv_alert(msg), 10, None)
    lattice.LatticeSink.publish_drone(sink, drone)
    assert entities[0]["entity_id"] == drone.id
    assert entities[0]["aliases"].name == "Scout-7"
