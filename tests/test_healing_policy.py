"""Policy, candidate selection and metrics for the healing engine.

These exercise the decision logic and the Prometheus exporter directly, with no
Docker needed — the engine's driver is never touched here.
"""
import pytest

from autonomous_system.core.healing import SelfHealingEngine, Target, CANDIDATES
from autonomous_system.core.observability import render_prometheus


def _engine():
    return SelfHealingEngine(db_manager=None)


def _container_target(name="web", **kw):
    t = Target(name, "container", container="c", **kw)
    t.last_good_image = "nginx:alpine"
    return t


def test_target_roundtrip_keeps_new_fields():
    t = Target("web", "container", container="c", cpu_threshold=75, mem_threshold=80,
               driver="docker", max_replicas=4)
    t.last_good_image = "nginx:alpine"
    back = Target.from_dict(t.to_dict())
    assert back.cpu_threshold == 75
    assert back.mem_threshold == 80
    assert back.max_replicas == 4
    assert back.last_good_image == "nginx:alpine"


def test_unknown_policy_picks_first_candidate_when_exploiting():
    e = _engine()
    e.epsilon = 0.0
    t = _container_target()
    assert e.decide(t, "down") == CANDIDATES["down"][0]


def test_policy_shifts_to_what_works():
    e = _engine()
    e.epsilon = 0.0
    t = _container_target()
    for _ in range(5):
        e._record_outcome("down", "restart_container", False)
    for _ in range(5):
        e._record_outcome("down", "recreate", True)
    assert e.decide(t, "down") == "recreate"


def test_flapping_target_gets_quarantined():
    e = _engine()
    t = _container_target(max_restarts=3)
    t.restarts = 3
    assert e.decide(t, "down") == "quarantine"


def test_load_failure_prefers_scale():
    e = _engine()
    e.epsilon = 0.0
    t = _container_target()
    assert e.decide(t, "high_cpu") == "scale"
    assert e.decide(t, "high_memory") == "scale"


def test_image_dependent_actions_filtered_without_known_image():
    e = _engine()
    t = Target("web", "container", container="c")  # no last_good_image
    cands = e._candidates(t, "down")
    assert "recreate" not in cands
    assert "rollback" not in cands
    assert "restart_container" in cands


def test_success_rate_math():
    e = _engine()
    e._record_outcome("down", "restart_container", True)
    e._record_outcome("down", "restart_container", False)
    assert e.success_rate("down", "restart_container") == pytest.approx(0.5)
    assert e.success_rate("down", "scale") is None


def test_prometheus_exposition_shape():
    e = _engine()
    t = _container_target()
    t.last_status = "healthy"
    e.targets[t.name] = t
    e._record_outcome("down", "restart_container", True)
    e.incidents.append({"outcome": "recovered"})
    text = render_prometheus(e)
    assert "phoenix_targets_total 1" in text
    assert 'phoenix_target_up{target="web"} 1' in text
    assert 'phoenix_policy_success_rate{failure="down",action="restart_container"} 1.0000' in text
    assert 'phoenix_incident_outcomes_total{outcome="recovered"} 1' in text
    # every TYPE line must be valid prometheus
    for line in text.splitlines():
        if line.startswith("# TYPE"):
            assert line.split()[-1] in ("gauge", "counter", "histogram")
