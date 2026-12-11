#!/usr/bin/env python3
"""The MQTT sink must not remember every drone it has ever seen."""

import sinks.mqtt_sink as mqtt_sink
from sinks.mqtt_sink import MqttSink


def make_sink(monkeypatch, limit):
    monkeypatch.setattr(mqtt_sink, "MAX_CACHED_DRONES", limit)
    sink = MqttSink.__new__(MqttSink)
    sink._state_cache = {}
    sink._seen_for_ha = set()
    sink.aggregate_topic = None
    sink.per_drone_enabled = False
    return sink


def test_cache_is_capped(monkeypatch):
    sink = make_sink(monkeypatch, 3)
    for i in range(50):
        sink._seen_for_ha.add(f"drone-{i}")
        sink._merge_and_publish(f"drone-{i}", {"lat": i})
    assert list(sink._state_cache) == ["drone-47", "drone-48", "drone-49"]
    assert sink._seen_for_ha == {"drone-47", "drone-48", "drone-49"}


def test_active_drone_is_kept(monkeypatch):
    sink = make_sink(monkeypatch, 3)
    sink._merge_and_publish("drone-A", {"lat": 1.0})
    for i in range(20):
        sink._merge_and_publish(f"drone-{i}", {"lat": i})
        sink._merge_and_publish("drone-A", {"pilot_lat": i})
    assert sink._state_cache["drone-A"] == {"id": "drone-A", "lat": 1.0, "pilot_lat": 19}
