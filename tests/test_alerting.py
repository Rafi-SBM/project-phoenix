"""Alert routing: severity floor, failure filter, and dedupe window."""
from autonomous_system.core.alerting import AlertManager
from autonomous_system.core.healing import _severity


def test_severity_mapping():
    assert _severity("recovered") == "info"
    assert _severity("restart_failed") == "warning"
    assert _severity("driver_unavailable") == "warning"
    assert _severity("quarantined") == "critical"
    assert _severity("deferred") == "low"
    assert _severity("muted") == "low"


def test_min_severity_floor():
    a = AlertManager(db_manager=None)
    cfg = {"url": "http://x", "min_severity": "warning", "failures": []}
    assert a._wants(cfg, {"severity": "critical", "failure": "down"}) is True
    assert a._wants(cfg, {"severity": "warning", "failure": "down"}) is True
    assert a._wants(cfg, {"severity": "info", "failure": "down"}) is False


def test_failure_filter():
    a = AlertManager(db_manager=None)
    cfg = {"url": "http://x", "min_severity": "low", "failures": ["high_cpu"]}
    assert a._wants(cfg, {"severity": "info", "failure": "high_cpu"}) is True
    assert a._wants(cfg, {"severity": "info", "failure": "down"}) is False


def test_dedupe_window():
    a = AlertManager(db_manager=None)
    a.dedup_seconds = 300
    inc = {"target": "web", "failure": "down", "outcome": "recovered"}
    assert a._deduped("hook", inc) is False   # first time through
    assert a._deduped("hook", inc) is True    # same incident again, suppressed


def test_dedupe_disabled():
    a = AlertManager(db_manager=None)
    a.dedup_seconds = 0
    inc = {"target": "web", "failure": "down", "outcome": "recovered"}
    assert a._deduped("hook", inc) is False
    assert a._deduped("hook", inc) is False
