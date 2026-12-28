"""Policy, candidate selection and metrics for the healing engine.

These exercise the decision logic and the Prometheus exporter directly, with no
Docker needed — the engine's driver is never touched here.
"""
import pytest

from autonomous_system.core.healing import (
    SelfHealingEngine, Target, CANDIDATES, _promql_scalar,
)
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


def test_latency_anomaly_needs_warmup_then_flags_spike():
    e = _engine()
    t = Target("api", "http", url="http://x", latency_sigma=3)
    # warmup: steady ~100ms, no flag while the window is small
    for _ in range(8):
        slow, _ = e._latency_anomaly(t, 100.0 + (hash(_) % 3))
        assert slow is False
    slow, why = e._latency_anomaly(t, 5000.0)
    assert slow is True
    assert "baseline" in why


def test_latency_anomaly_off_without_sigma():
    e = _engine()
    t = Target("api", "http", url="http://x")
    for _ in range(20):
        slow, _ = e._latency_anomaly(t, 100.0)
        assert slow is False


def test_blocking_dependency_defers_action():
    e = _engine()
    db = Target("db", "container", container="db")
    db.last_status = "unhealthy"
    web = Target("web", "container", container="web", depends_on=["db"])
    e.targets["db"] = db
    e.targets["web"] = web
    assert e._blocking_dependency(web) == "db"
    db.last_status = "healthy"
    assert e._blocking_dependency(web) is None


def test_mttr_average():
    e = _engine()
    e._record_mttr("down", 1000)
    e._record_mttr("down", 3000)
    assert e.mttr_avg()["down"] == 2000


def test_muted_and_depends_on_survive_roundtrip():
    t = Target("web", "container", container="c", muted=True, depends_on=["db"])
    back = Target.from_dict(t.to_dict())
    assert back.muted is True
    assert back.depends_on == ["db"]


def test_promql_scalar_parsing():
    vector = {"status": "success", "data": {"resultType": "vector",
              "result": [{"metric": {}, "value": [1700000000, "42"]}]}}
    assert _promql_scalar(vector) == 42.0
    scalar = {"status": "success", "data": {"resultType": "scalar",
              "result": [1700000000, "3.5"]}}
    assert _promql_scalar(scalar) == 3.5
    empty = {"status": "success", "data": {"resultType": "vector", "result": []}}
    assert _promql_scalar(empty) is None
    assert _promql_scalar({"status": "error"}) is None


def test_metric_breach_prefers_scale():
    e = _engine()
    e.epsilon = 0.0
    t = _container_target()
    assert e.decide(t, "metric_breach") == "scale"


def test_note_image_dedupes_and_caps_history():
    t = Target("web", "container", container="c")
    t.note_image("nginx:1.25")
    t.note_image("nginx:1.25")      # same, ignored
    t.note_image("nginx:1.26")
    assert t.image_history == ["nginx:1.25", "nginx:1.26"]
    assert t.last_good_image == "nginx:1.26"
    for i in range(15):
        t.note_image(f"nginx:img{i}")
    assert len(t.image_history) == 10   # capped


@pytest.mark.asyncio
async def test_rollback_needs_prior_image():
    e = _engine()
    t = Target("web", "container", container="c")
    t.note_image("nginx:1.26")        # only one image known
    e.targets["web"] = t
    result = await e.rollback_to("web")
    assert "error" in result
    missing = await e.rollback_to("nope")
    assert "error" in missing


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
