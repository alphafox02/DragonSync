"""Producer-defined signal contacts stay separate from drone addresses."""
import json
from queue import Queue
from types import SimpleNamespace
from unittest.mock import Mock
from xml.etree import ElementTree as ET

import pytest

zmq = pytest.importorskip("zmq")

from ingest import signal_ingest as ingest
from monitors.signal_manager import SignalManager
from sinks.mqtt_sink import MqttSink


def envelope(contact="001A", **changes):
    info = dict(source="example_candidate", alert=True, signal_type="example",
                center_hz=123000000, bandwidth_hz=0, contact_id=contact)
    info.update(changes)
    return [{"Basic ID": {"id": "Example-" + str(contact)}}, {"Signal Info": info}]


@pytest.mark.parametrize("bad", [None, 12, True, "", "bad/id", "bad id", "x\n", "a"*65])
def test_invalid_contact(bad):
    assert ingest._parse_fpv_alert(envelope(bad)) is None


@pytest.mark.parametrize("change", [
    dict(alert=1), dict(alert="true"), dict(alert=False), dict(source="energy"),
    dict(source=""), dict(signal_type="../"), dict(signal_type="two-words"),
    dict(net_id=0), dict(link_id=0), dict(has_mavlink=True),
])
def test_no_mixed_identity_or_implicit_authorization(change):
    assert ingest._parse_fpv_alert(envelope(**change)) is None


def test_never_join_two_observations():
    assert ingest._parse_fpv_alert(envelope() + envelope("002B")) is None
    assert ingest._parse_fpv_alert(envelope() + [{"Signal Info": {}}]) is None


def test_family_and_contact_not_frequency_or_display_name():
    def uid(**changes):
        data = ingest._parse_fpv_alert(envelope(**changes)[1:])
        assert ingest._rf_drone_id(data) is None
        assert ingest._signal_callsign(data, data["signal_type"]) == "001A"
        return ingest._compute_signal_uid(data)

    assert uid() == uid(center_hz=125000000) == "signal-contact-example-001A"
    assert uid() != uid(signal_type="other")


def link(family, number=0x1234, center=915000000):
    return [{"Basic ID": {"id": f"{family.upper()}-LINK-{number:04X}"}},
            {"Signal Info": {"source": family + "_confirm", "signal_type": "lora_css",
                             "center_hz": center, "link_id": number, "has_mavlink": False}}]


@pytest.mark.parametrize("number", [0, 0x1234, 0xFFFF])
def test_link_address_is_scoped_by_protocol(number):
    for family, namespace in (("mlrs", "lora_css"), ("elrs", "elrs")):
        a = ingest._parse_fpv_alert(link(family, number))
        uid = ingest._compute_signal_uid(a)
        assert uid == f"{namespace}-link-{number:04X}"
        assert ingest._rf_drone_id(a) == f"drone-{family.upper()}-LINK-{number:04X}"
        assert uid == ingest._compute_signal_uid(dict(a, center_hz=922000000))
        assert uid != ingest._compute_signal_uid(dict(a, link_id=number ^ 1))
        assert uid == ingest._compute_signal_uid(dict(a, alert_id="different label"))


@pytest.mark.parametrize("reverse", [False, True])
def test_same_number_does_not_share_throttle_or_refresh_another_track(reverse):
    calls = Queue()
    manager, drones = SignalManager(), Mock()
    # A prior position fix exists for mLRS only. ELRS still needs its marker.
    drones.touch.side_effect = lambda uid: uid == "drone-MLRS-LINK-1234"
    payloads = [link("mlrs"), link("elrs", center=2449900000)]
    if reverse:
        payloads.reverse()
    with zmq.Context() as ctx, ctx.socket(zmq.XPUB) as pub:
        pub.setsockopt(zmq.LINGER, 0)
        port = pub.bind_to_random_port("tcp://127.0.0.1")
        thread, stop = ingest.start_signal_worker(
            zmq_host="127.0.0.1", zmq_port=port, min_send_interval=60,
            signal_manager=manager, drone_manager=drones,
            cot_messenger=SimpleNamespace(send_cot=calls.put),
            system_status_provider=lambda: SimpleNamespace(lat=1., lon=2., alt=3.),
        )
        try:
            assert pub.poll(3000) and pub.recv() == b"\x01"
            for row in payloads * 2:
                pub.send_json(row)
            # Ordered end marker ensures both repeats reached the worker.
            pub.send_json(envelope("END"))
            ids = []
            while not ids or ids[-1] != "signal-contact-example-END":
                ids.append(ET.fromstring(calls.get(timeout=3)).get("uid"))
        finally:
            stop.set()
            thread.join(timeout=3)
    assert not thread.is_alive()
    assert ids == ["elrs-link-1234", "signal-contact-example-END"]
    assert {s["uid"] for s in manager.export_signals()} == {
        "lora_css-link-1234", "elrs-link-1234", "signal-contact-example-END"}
    assert sorted(c.args[0] for c in drones.touch.call_args_list) == [
        "drone-ELRS-LINK-1234", "drone-MLRS-LINK-1234"]
    drones.update_or_add_drone.assert_not_called()


def test_worker_contact_delivery_and_throttle():
    manager = SignalManager()
    drones = Mock()
    calls = Queue()
    broker = Mock()
    broker.publish.return_value.rc = 0
    # Exercise the real serializer and publish path without a broker.
    mqtt = MqttSink.__new__(MqttSink)
    mqtt.client = broker
    mqtt.signals_enabled = True
    mqtt.signals_topic = "test/signals"
    mqtt.qos = 0
    mqtt.retain_state = mqtt.ha_enabled = False
    legacy = envelope("plain")
    del legacy[-1]["Signal Info"]["contact_id"]

    with zmq.Context() as ctx, ctx.socket(zmq.XPUB) as pub:
        pub.setsockopt(zmq.LINGER, 0)
        port = pub.bind_to_random_port("tcp://127.0.0.1")
        thread, stop = ingest.start_signal_worker(
            zmq_host="127.0.0.1", zmq_port=port, min_send_interval=60,
            signal_manager=manager, drone_manager=drones, mqtt_sink=mqtt,
            cot_messenger=SimpleNamespace(send_cot=calls.put),
            system_status_provider=lambda: SimpleNamespace(lat=1., lon=2., alt=3.),
        )
        try:
            assert pub.poll(3000) and pub.recv() == b"\x01"
            for row in (envelope(), envelope(center_hz=125000000), envelope("002B"), legacy):
                pub.send_json(row)
            messages = [ET.fromstring(calls.get(timeout=3)) for _ in range(3)]
        finally:
            stop.set()
            thread.join(timeout=3)

    records = manager.export_signals()
    states = [json.loads(c.args[1]) for c in broker.publish.call_args_list]
    assert not thread.is_alive() and not drones.method_calls and calls.empty()
    ids = ["signal-contact-example-001A", "signal-contact-example-002B", "example-alert-123MHz"]
    for rows in (records, states):
        assert [s["uid"] for s in rows] == ids
        assert [s.get("contact_id") for s in rows] == ["001A", "002B", None]
        assert "contact_id" not in rows[-1]
    assert [m.get("uid") for m in messages] == ids
    for msg, row in zip(messages, records):
        assert msg.get("type") == "b-m-p-s-s"
        assert msg.find("detail/contact").get("callsign") == row["callsign"]
        remarks = msg.findtext("detail/remarks")
        if "contact_id" in row:
            assert "contact_id=" + row["contact_id"] in remarks
            assert "not aircraft position" in remarks
            assert "bandwidth_hz=" not in remarks
        else:
            assert "contact_id=" not in remarks


def test_contact_waits_for_real_anchor_without_spending_throttle():
    calls = Queue()
    manager, drones = SignalManager(), Mock()
    provider = Mock(side_effect=[None, SimpleNamespace(lat=0., lon=0., alt=0.),
                                 SimpleNamespace(lat=1., lon=2., alt=3.)])
    with zmq.Context() as ctx, ctx.socket(zmq.XPUB) as pub:
        pub.setsockopt(zmq.LINGER, 0)
        port = pub.bind_to_random_port("tcp://127.0.0.1")
        thread, stop = ingest.start_signal_worker(
            zmq_host="127.0.0.1", zmq_port=port, min_send_interval=60,
            signal_manager=manager, drone_manager=drones,
            cot_messenger=SimpleNamespace(send_cot=calls.put),
            system_status_provider=provider,
        )
        try:
            assert pub.poll(3000) and pub.recv() == b"\x01"
            pub.send_json(envelope())
            pub.send_json(envelope())
            pub.send_json(envelope() + [{"Location/Vector Message": {"latitude": 0, "longitude": 0}}])
            pub.send_json(envelope("002B") + [{"Location/Vector Message": {"latitude": 4, "longitude": 5}}])
            for _ in range(2):
                calls.get(timeout=3)
        finally:
            stop.set()
            thread.join(timeout=3)
    assert provider.call_count == 3 and not drones.method_calls
    assert [(s["contact_id"], s["sensor_lat"], s["sensor_lon"]) for s in
            manager.export_signals()] == [("001A", 1., 2.), ("002B", 4., 5.)]
