"""Bounded contact retention, independent of RF protocol or arrival order."""

from unittest.mock import patch

import pytest

from monitors.signal_manager import SignalManager


def visible(manager):
    return [row["uid"] for row in manager.export_signals()]


@pytest.mark.parametrize("capacity", [0, 1, 3, 200])
def test_overflow_keeps_most_recent_contacts(capacity):
    manager = SignalManager(max_signals=capacity)
    for i in range(capacity + 4):
        manager.add_signal({"uid": str(i)})
        assert visible(manager) == [
            str(j) for j in range(max(0, i + 1 - capacity), i + 1)
        ]


def test_refresh_protects_only_that_contact_and_expiry_releases_space():
    manager = SignalManager(max_signals=3, ttl_s=10)
    with patch("monitors.signal_manager.time.time") as now:
        now.return_value = 100
        for uid in ("A", "B", "C"):
            manager.add_signal({"uid": uid})
        now.return_value = 106
        manager.add_signal({"uid": "A", "label": "updated"})
        manager.add_signal({"uid": "D"})
        assert visible(manager) == ["C", "A", "D"]
        assert manager.export_signals()[1]["label"] == "updated"
        now.return_value = 110
        assert visible(manager) == ["A", "D"]
        manager.add_signal({"uid": "B"})
        assert visible(manager) == ["A", "D", "B"]
        now.return_value = 116
        assert visible(manager) == ["B"]
