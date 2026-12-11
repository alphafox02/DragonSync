#!/usr/bin/env python3
"""Routine conditions shouldn't fill the log."""

import logging
from types import SimpleNamespace

import pytest

from core import Drone, DroneManager
from sinks.mqtt_sink import MqttSink
from utils.config import get_float


@pytest.mark.parametrize("value", ["Unknown", "unknown", "N/A", "Undefined", " N/A "])
def test_missing_readings_are_quiet(value, caplog):
    with caplog.at_level(logging.WARNING):
        assert get_float(value, 2.5) == 2.5
    assert not caplog.records


def test_bad_number_still_warns(caplog):
    with caplog.at_level(logging.WARNING):
        assert get_float("abc") == 0.0
    assert "abc" in caplog.text


def test_mqtt_outage_logs_once_each_way(caplog):
    sink = MqttSink.__new__(MqttSink)
    with caplog.at_level(logging.INFO):
        for rc in (0, 4, 4, 4, 0, 0, 4):
            sink._warn_if_publish_failed(SimpleNamespace(rc=rc))
    assert [r.getMessage() for r in caplog.records] == [
        "MQTT publish failing (rc=4)",
        "MQTT publish working again",
        "MQTT publish failing (rc=4)",
    ]


def test_drone_not_in_faa_lookup_is_logged_once(caplog):
    manager = DroneManager(max_verified_drones=2, max_unverified_drones=2)
    with caplog.at_level(logging.INFO):
        for _ in range(3):
            manager.update_or_add_drone("drone-X", Drone(
                id="drone-X", lat=1.0, lon=2.0, speed=0, vspeed=0, alt=0, height=0,
                pilot_lat=0, pilot_lon=0, description="", mac="", rssi=-50))
    assert caplog.text.count("Added unverified drone: drone-X") == 1
