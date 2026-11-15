#!/usr/bin/env python3
"""altitude stays gpsd's alt; altitude_hae comes from altHAE when gpsd has it."""

import pytest

gps_client = pytest.importorskip("gps.client")
wardragon_monitor = pytest.importorskip("wardragon_monitor")


class _FakeGpsd:
    def __init__(self, tpv):
        self.sock = type("S", (), {"settimeout": lambda self, t: None})()
        self._reports = iter([gps_client.dictwrapper({"class": "VERSION"}),
                              gps_client.dictwrapper(tpv)])

    def next(self):
        return next(self._reports)


def _gps_data(monkeypatch, tpv):
    monkeypatch.setitem(wardragon_monitor.STATIC_GPS, "lat", None)
    monkeypatch.setitem(wardragon_monitor.STATIC_GPS, "lon", None)
    monkeypatch.setattr(wardragon_monitor, "gps", lambda **kw: _FakeGpsd(tpv))
    return wardragon_monitor.get_gps_data()


def test_altitude_hae_is_reported_beside_altitude(monkeypatch):
    data = _gps_data(monkeypatch, {"class": "TPV", "mode": 3, "lat": 25.96, "lon": -97.21,
                                   "alt": 0.258, "altHAE": -17.392})
    assert data["altitude"] == 0.258
    assert data["altitude_hae"] == -17.392


def test_older_gpsd_without_althae(monkeypatch):
    data = _gps_data(monkeypatch, {"class": "TPV", "mode": 3, "lat": 25.96, "lon": -97.21,
                                   "alt": 0.258})
    assert data["altitude"] == 0.258
    assert data["altitude_hae"] == "N/A"
