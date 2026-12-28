"""Prometheus exposition for the healing loop.

Turns the engine's live state and learned policy into the Prometheus text format
so a scraper can graph targets up/down, restart counts, and recovery success
rates per failure and action. No client library needed — it's plain text.
"""
from typing import List


def _escape(label: str) -> str:
    return str(label).replace("\\", "\\\\").replace('"', '\\"')


def render_prometheus(engine) -> str:
    lines: List[str] = []

    lines.append("# HELP phoenix_targets_total Targets registered with the engine.")
    lines.append("# TYPE phoenix_targets_total gauge")
    lines.append(f"phoenix_targets_total {len(engine.targets)}")

    lines.append("# HELP phoenix_target_up Whether a target's last probe was healthy.")
    lines.append("# TYPE phoenix_target_up gauge")
    lines.append("# HELP phoenix_target_restarts Restart attempts since the target last went bad.")
    lines.append("# TYPE phoenix_target_restarts gauge")
    for t in engine.targets.values():
        name = _escape(t.name)
        up = 1 if t.last_status == "healthy" else 0
        lines.append(f'phoenix_target_up{{target="{name}"}} {up}')
        lines.append(f'phoenix_target_restarts{{target="{name}"}} {t.restarts}')

    muted = sum(1 for t in engine.targets.values() if getattr(t, "muted", False))
    lines.append("# HELP phoenix_targets_muted Targets currently muted.")
    lines.append("# TYPE phoenix_targets_muted gauge")
    lines.append(f"phoenix_targets_muted {muted}")

    incidents = engine.get_incidents(10000)
    lines.append("# HELP phoenix_incidents_total Incidents recorded.")
    lines.append("# TYPE phoenix_incidents_total counter")
    lines.append(f"phoenix_incidents_total {len(incidents)}")

    by_outcome = {}
    for inc in incidents:
        o = inc.get("outcome", "unknown")
        by_outcome[o] = by_outcome.get(o, 0) + 1
    lines.append("# HELP phoenix_incident_outcomes_total Incidents by outcome.")
    lines.append("# TYPE phoenix_incident_outcomes_total counter")
    for outcome, n in sorted(by_outcome.items()):
        lines.append(f'phoenix_incident_outcomes_total{{outcome="{_escape(outcome)}"}} {n}')

    lines.append("# HELP phoenix_policy_attempts Recovery attempts per failure and action.")
    lines.append("# TYPE phoenix_policy_attempts counter")
    lines.append("# HELP phoenix_policy_successes Successful recoveries per failure and action.")
    lines.append("# TYPE phoenix_policy_successes counter")
    lines.append("# HELP phoenix_policy_success_rate Learned success rate per failure and action.")
    lines.append("# TYPE phoenix_policy_success_rate gauge")
    for key, s in engine.stats.items():
        failure, _, action = key.partition("|")
        labels = f'failure="{_escape(failure)}",action="{_escape(action)}"'
        attempts = s.get("attempts", 0)
        successes = s.get("successes", 0)
        rate = successes / attempts if attempts else 0.0
        lines.append(f"phoenix_policy_attempts{{{labels}}} {attempts}")
        lines.append(f"phoenix_policy_successes{{{labels}}} {successes}")
        lines.append(f"phoenix_policy_success_rate{{{labels}}} {rate:.4f}")

    mttr = engine.mttr_avg() if hasattr(engine, "mttr_avg") else {}
    if mttr:
        lines.append("# HELP phoenix_mttr_ms Mean time to recovery per failure, milliseconds.")
        lines.append("# TYPE phoenix_mttr_ms gauge")
        for failure, ms in sorted(mttr.items()):
            lines.append(f'phoenix_mttr_ms{{failure="{_escape(failure)}"}} {ms}')

    return "\n".join(lines) + "\n"
