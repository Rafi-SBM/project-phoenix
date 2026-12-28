"""Self-healing engine.

Watches real targets (an HTTP endpoint or a container/workload), detects real
failures from their actual state and resource use, and recovers them with a real
action chosen from what has actually worked before. Every outcome feeds a
per-failure policy that is kept in Postgres. Nothing here is simulated — the
recovery actions touch live infrastructure through a driver.
"""
import asyncio
import logging
import os
import statistics
import time
import uuid
from collections import deque
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

import aiohttp

from autonomous_system.core.drivers import DriverUnavailable, get_driver

logger = logging.getLogger("self_healing")


# candidate actions per failure kind, best-first as a starting guess.
# the policy reorders these by what actually works over time.
CANDIDATES: Dict[str, List[str]] = {
    "down": ["restart_container", "recreate", "rollback"],
    "missing": ["recreate", "rollback"],
    "unreachable": ["restart_container", "recreate"],
    "timeout": ["restart_container", "recreate"],
    "unhealthy": ["restart_container", "recreate"],
    "high_cpu": ["scale", "restart_container"],
    "high_memory": ["scale", "restart_container"],
    "slow": ["scale", "restart_container"],
    "metric_breach": ["scale", "restart_container"],
}
_DEFAULT_CANDIDATES = ["restart_container", "recreate"]


class Target:
    """Something to watch. An HTTP endpoint, a container, or both: probe the URL
    and act on the container when it goes bad."""

    def __init__(self, name: str, kind: str, url: str = None, container: str = None,
                 timeout_seconds: float = 5.0, unhealthy_after: int = 1,
                 max_restarts: int = 3, cpu_threshold: float = None,
                 mem_threshold: float = None, driver: str = "docker",
                 max_replicas: int = 3, latency_sigma: float = None,
                 muted: bool = False, depends_on: List[str] = None,
                 metric_query: str = None, metric_threshold: float = None,
                 prometheus_url: str = None):
        self.name = name
        self.kind = kind                      # "http" | "container"
        self.url = url
        self.container = container
        self.timeout_seconds = timeout_seconds
        self.unhealthy_after = unhealthy_after
        self.max_restarts = max_restarts
        self.cpu_threshold = cpu_threshold    # percent, None to ignore
        self.mem_threshold = mem_threshold    # percent, None to ignore
        self.driver = driver
        self.max_replicas = max_replicas
        self.latency_sigma = latency_sigma    # flag a slow response past mean + N*std
        self.muted = muted                    # observe but don't act
        self.depends_on = depends_on or []    # don't act while these are unhealthy
        self.metric_query = metric_query      # PromQL to evaluate against a scraper
        self.metric_threshold = metric_threshold
        self.prometheus_url = prometheus_url
        # runtime state
        self.consecutive_failures = 0
        self.restarts = 0
        self.last_status = "unknown"
        self.last_detail = ""
        self.last_checked: Optional[str] = None
        self.last_good_image: Optional[str] = None
        self.image_history: List[str] = []
        self.unhealthy_since: Optional[float] = None
        self.latencies = deque(maxlen=50)

    def note_image(self, image: str) -> None:
        """Remember an image seen while healthy; keep a short, de-duped history."""
        if not image:
            return
        self.last_good_image = image
        if not self.image_history or self.image_history[-1] != image:
            self.image_history.append(image)
            self.image_history = self.image_history[-10:]

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "url": self.url,
            "container": self.container,
            "timeout_seconds": self.timeout_seconds,
            "unhealthy_after": self.unhealthy_after,
            "max_restarts": self.max_restarts,
            "cpu_threshold": self.cpu_threshold,
            "mem_threshold": self.mem_threshold,
            "driver": self.driver,
            "max_replicas": self.max_replicas,
            "latency_sigma": self.latency_sigma,
            "muted": self.muted,
            "depends_on": self.depends_on,
            "metric_query": self.metric_query,
            "metric_threshold": self.metric_threshold,
            "prometheus_url": self.prometheus_url,
            "last_status": self.last_status,
            "last_detail": self.last_detail,
            "last_checked": self.last_checked,
            "last_good_image": self.last_good_image,
            "image_history": self.image_history,
            "restarts": self.restarts,
        }

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "Target":
        t = cls(
            name=d["name"], kind=d["kind"], url=d.get("url"), container=d.get("container"),
            timeout_seconds=d.get("timeout_seconds", 5.0),
            unhealthy_after=d.get("unhealthy_after", 1),
            max_restarts=d.get("max_restarts", 3),
            cpu_threshold=d.get("cpu_threshold"),
            mem_threshold=d.get("mem_threshold"),
            driver=d.get("driver", "docker"),
            max_replicas=d.get("max_replicas", 3),
            latency_sigma=d.get("latency_sigma"),
            muted=d.get("muted", False),
            depends_on=d.get("depends_on") or [],
            metric_query=d.get("metric_query"),
            metric_threshold=d.get("metric_threshold"),
            prometheus_url=d.get("prometheus_url"),
        )
        t.last_good_image = d.get("last_good_image")
        t.image_history = d.get("image_history") or []
        return t


class SelfHealingEngine:
    def __init__(self, db_manager=None, interval_seconds: int = 15):
        self.targets: Dict[str, Target] = {}
        self.incidents: List[Dict[str, Any]] = []
        self.db = db_manager
        self.interval = interval_seconds
        self._task: Optional[asyncio.Task] = None
        self._running = False
        self.epsilon = float(os.getenv("HEALING_EPSILON", "0.2"))
        # policy: "<failure>|<action>" -> {"attempts": n, "successes": n}
        self.stats: Dict[str, Dict[str, int]] = {}
        # mean time to recovery per failure: failure -> {"count": n, "total_ms": n}
        self.mttr: Dict[str, Dict[str, float]] = {}
        self.actions: Dict[str, Callable] = {
            "restart_container": _action_restart,
            "recreate": _action_recreate,
            "rollback": _action_rollback,
            "scale": _action_scale,
            "quarantine": _action_quarantine,
        }
        self._alert_hook: Optional[Callable] = None

    def set_alert_hook(self, hook: Callable) -> None:
        """Called with each incident dict after it's recorded."""
        self._alert_hook = hook

    def driver_for(self, t: Target):
        return get_driver(t.driver)

    # ---- target registry ----
    def add_target(self, target: Target) -> None:
        self.targets[target.name] = target
        if self.db:
            try:
                self.db.save_target(target.name, target.to_dict())
            except Exception as e:
                logger.warning(f"target not persisted: {e}")

    def remove_target(self, name: str) -> bool:
        existed = self.targets.pop(name, None) is not None
        if self.db:
            try:
                self.db.delete_target(name)
            except Exception as e:
                logger.warning(f"target delete not persisted: {e}")
        return existed

    def load_targets(self) -> None:
        if not self.db:
            return
        try:
            for row in self.db.get_all_targets():
                t = Target.from_dict(row)
                self.targets[t.name] = t
        except Exception as e:
            logger.warning(f"could not load targets: {e}")

    def load_policy(self) -> None:
        if not self.db:
            return
        try:
            for key, data in (self.db.get_all_policy() or {}).items():
                self.stats[key] = data
        except Exception as e:
            logger.warning(f"could not load policy: {e}")

    # ---- probes: real signals ----
    async def probe(self, t: Target) -> Tuple[bool, str, str]:
        """Return (healthy, failure_kind, detail). failure_kind is '' when healthy."""
        if t.url:
            healthy, failure, detail = await self._probe_http(t)
        elif t.container:
            healthy, failure, detail = self._probe_container(t)
        elif t.metric_query:
            healthy, failure, detail = True, "", "metric-only target"
        else:
            return False, "misconfigured", "target has no url, container or metric_query"

        if not healthy:
            return healthy, failure, detail
        # an http target can also watch a container's load
        if t.url and t.container and (t.cpu_threshold or t.mem_threshold):
            healthy, failure, detail = self._check_thresholds(t, detail)
            if not healthy:
                return healthy, failure, detail
        # external telemetry gate
        if t.metric_query:
            return await self._probe_metric(t, detail)
        return True, "", detail

    async def _probe_metric(self, t: Target, base_detail: str) -> Tuple[bool, str, str]:
        url = t.prometheus_url or os.getenv("PROMETHEUS_URL", "")
        if not url:
            return True, "", f"{base_detail} (no prometheus_url)"
        endpoint = url.rstrip("/") + "/api/v1/query"
        try:
            timeout = aiohttp.ClientTimeout(total=t.timeout_seconds)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                async with session.get(endpoint, params={"query": t.metric_query}) as resp:
                    data = await resp.json()
        except Exception as e:
            # a scraper hiccup shouldn't trigger a false recovery
            return True, "", f"{base_detail} (metric query failed: {e})"
        value = _promql_scalar(data)
        if value is None:
            return True, "", f"{base_detail} ({t.metric_query}: no data)"
        tail = f"{t.metric_query}={value}"
        if t.metric_threshold is not None and value >= t.metric_threshold:
            return False, "metric_breach", f"{base_detail} {tail} >= {t.metric_threshold}"
        return True, "", f"{base_detail} {tail}"

    async def _probe_http(self, t: Target) -> Tuple[bool, str, str]:
        try:
            timeout = aiohttp.ClientTimeout(total=t.timeout_seconds)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                start = time.monotonic()
                async with session.get(t.url) as resp:
                    ms = (time.monotonic() - start) * 1000
                    if 200 <= resp.status < 400:
                        slow, why = self._latency_anomaly(t, ms)
                        if slow:
                            return False, "slow", f"HTTP {resp.status} in {ms:.0f}ms ({why})"
                        return True, "", f"HTTP {resp.status} in {ms:.0f}ms"
                    return False, f"http_{resp.status}", f"HTTP {resp.status} in {ms:.0f}ms"
        except asyncio.TimeoutError:
            return False, "timeout", f"no response within {t.timeout_seconds}s"
        except Exception as e:
            return False, "unreachable", f"request failed: {e}"

    def _probe_container(self, t: Target) -> Tuple[bool, str, str]:
        try:
            info = self.driver_for(t).inspect(t.container)
        except DriverUnavailable as e:
            return False, "driver_unavailable", str(e)
        if not info.get("exists"):
            return False, "missing", info.get("detail", "not found")
        status = info.get("status")
        health = info.get("health")
        if status != "running":
            return False, "down", f"status={status} health={health}"
        if health not in (None, "healthy"):
            return False, "unhealthy", f"status={status} health={health}"
        if info.get("image"):
            t.note_image(info["image"])
        if t.cpu_threshold or t.mem_threshold:
            return self._check_thresholds(t, f"status={status} health={health}")
        return True, "", f"status={status} health={health}"

    def _latency_anomaly(self, t: Target, ms: float) -> Tuple[bool, str]:
        """Flag a response that's slow against the target's own rolling baseline."""
        window = list(t.latencies)
        t.latencies.append(ms)
        if not t.latency_sigma or len(window) < 8:
            return False, ""
        mean = statistics.fmean(window)
        std = statistics.pstdev(window)
        if std <= 0:
            return False, ""
        ceiling = mean + t.latency_sigma * std
        if ms > ceiling:
            return True, f"{ms:.0f}ms > {ceiling:.0f}ms baseline"
        return False, ""

    def _check_thresholds(self, t: Target, base_detail: str) -> Tuple[bool, str, str]:
        s = self.driver_for(t).stats(t.container)
        cpu = s.get("cpu_percent")
        mem = s.get("mem_percent")
        tail = f" cpu={cpu}% mem={mem}%"
        if t.cpu_threshold and cpu is not None and cpu >= t.cpu_threshold:
            return False, "high_cpu", base_detail + tail
        if t.mem_threshold and mem is not None and mem >= t.mem_threshold:
            return False, "high_memory", base_detail + tail
        return True, "", base_detail + tail

    # ---- learning ----
    def _record_outcome(self, failure: str, action: str, success: bool) -> None:
        key = f"{failure}|{action}"
        s = self.stats.setdefault(key, {"attempts": 0, "successes": 0})
        s["attempts"] += 1
        if success:
            s["successes"] += 1
        if self.db:
            try:
                self.db.save_policy(key, s)
            except Exception as e:
                logger.warning(f"policy not persisted: {e}")

    def success_rate(self, failure: str, action: str) -> Optional[float]:
        s = self.stats.get(f"{failure}|{action}")
        if not s or s["attempts"] == 0:
            return None
        return s["successes"] / s["attempts"]

    def _record_mttr(self, failure: str, ms: float) -> None:
        m = self.mttr.setdefault(failure, {"count": 0, "total_ms": 0.0})
        m["count"] += 1
        m["total_ms"] += ms

    def mttr_avg(self) -> Dict[str, float]:
        return {f: round(m["total_ms"] / m["count"]) for f, m in self.mttr.items() if m["count"]}

    # ---- decision: epsilon-greedy over actions that fit the failure ----
    def _candidates(self, t: Target, failure: str) -> List[str]:
        if failure.startswith("http_"):
            base = list(_DEFAULT_CANDIDATES)
        else:
            base = list(CANDIDATES.get(failure, _DEFAULT_CANDIDATES))
        out = []
        for a in base:
            if a in ("recreate", "rollback", "scale") and not (t.last_good_image):
                # these need an image to redeploy from; skip until we've seen one
                if a != "scale":
                    continue
                if not t.last_good_image:
                    continue
            out.append(a)
        return out or ["restart_container"]

    def decide(self, t: Target, failure: str) -> str:
        if not t.container:
            return "none"
        if t.restarts >= t.max_restarts:
            # restarts aren't fixing it; stop flapping and quarantine
            return "quarantine"
        candidates = self._candidates(t, failure)
        import random
        if random.random() < self.epsilon:
            return random.choice(candidates)
        # exploit: highest known success rate, unknown treated optimistically
        best, best_score = candidates[0], -1.0
        for a in candidates:
            rate = self.success_rate(failure, a)
            score = 1.0 if rate is None else rate
            if score > best_score:
                best, best_score = a, score
        return best

    # ---- one monitoring cycle ----
    async def run_cycle(self) -> List[Dict[str, Any]]:
        new_incidents: List[Dict[str, Any]] = []
        for t in list(self.targets.values()):
            healthy, failure, detail = await self.probe(t)
            t.last_checked = datetime.now().isoformat()
            t.last_detail = detail
            if healthy:
                if t.consecutive_failures or t.restarts:
                    logger.info(f"target '{t.name}' healthy again")
                t.consecutive_failures = 0
                t.restarts = 0
                t.unhealthy_since = None
                t.last_status = "healthy"
                continue

            t.consecutive_failures += 1
            t.last_status = "muted" if t.muted else "unhealthy"
            if t.unhealthy_since is None:
                t.unhealthy_since = time.time()
            if t.consecutive_failures < t.unhealthy_after:
                continue

            if t.muted:
                new_incidents.append(
                    self._record_incident(t, failure, detail, "none", "muted", "target is muted"))
                continue

            blocker = self._blocking_dependency(t)
            if blocker:
                new_incidents.append(
                    self._record_incident(t, failure, detail, "none", "deferred",
                                          f"waiting on dependency '{blocker}'"))
                continue

            action = self.decide(t, failure)
            outcome, result_detail = await self._act(t, action, failure)
            new_incidents.append(
                self._record_incident(t, failure, detail, action, outcome, result_detail)
            )
        return new_incidents

    def _blocking_dependency(self, t: Target) -> Optional[str]:
        """Name of a dependency that's currently unhealthy, if any — heal it first."""
        for dep in t.depends_on:
            d = self.targets.get(dep)
            if d is not None and d.last_status not in ("healthy", "unknown"):
                return dep
        return None

    async def _act(self, t: Target, action: str, failure: str) -> Tuple[str, str]:
        fn = self.actions.get(action)
        if fn is None or not t.container:
            return "no_action", "no action to run"
        if action in ("restart_container", "recreate", "rollback"):
            t.restarts += 1
        try:
            recovered, result_detail = await fn(self, t, failure)
        except DriverUnavailable as e:
            self._record_outcome(failure, action, False)
            return "driver_unavailable", str(e)
        self._record_outcome(failure, action, recovered)
        if recovered:
            if action != "quarantine":
                t.consecutive_failures = 0
                t.restarts = 0
            outcome = "quarantined" if action == "quarantine" else "recovered"
            return outcome, result_detail
        return f"{action}_failed", result_detail

    def _record_incident(self, t, failure, detail, action, outcome, result_detail) -> Dict[str, Any]:
        recovery_ms = None
        if outcome == "recovered" and t.unhealthy_since:
            recovery_ms = round((time.time() - t.unhealthy_since) * 1000)
            self._record_mttr(failure, recovery_ms)
            t.unhealthy_since = None
        incident = {
            "id": str(uuid.uuid4()),
            "target": t.name,
            "failure": failure,
            "detail": detail,
            "action": action,
            "outcome": outcome,
            "result_detail": result_detail,
            "recovery_time_ms": recovery_ms,
            "severity": _severity(outcome),
            "timestamp": datetime.now().isoformat(),
        }
        self.incidents.append(incident)
        logger.info(
            f"incident target={t.name} failure={failure} action={action} outcome={outcome}"
        )
        if self.db:
            try:
                self.db.save_incident(incident["id"], incident)
            except Exception as e:
                logger.warning(f"incident not persisted: {e}")
        if self._alert_hook:
            try:
                self._alert_hook(incident)
            except Exception as e:
                logger.warning(f"alert hook failed: {e}")
        return incident

    async def rollback_to(self, name: str, image: Optional[str] = None) -> Dict[str, Any]:
        """Redeploy a target's container from a specific image. Defaults to the
        previous image in its history (one step back)."""
        t = self.targets.get(name)
        if t is None or not t.container:
            return {"error": "target not found or not a container"}
        if image is None:
            if len(t.image_history) < 2:
                return {"error": "no prior image in history"}
            image = t.image_history[-2]
        driver = self.driver_for(t)
        ok, detail = driver.recreate(t.container, image=image)
        recovered = ok and await _settle(driver, t.container)
        outcome = "recovered" if recovered else "rollback_failed"
        self._record_outcome("manual_rollback", "rollback", recovered)
        incident = self._record_incident(t, "manual_rollback", f"rollback to {image}",
                                          "rollback", outcome, detail)
        return {"image": image, "outcome": outcome, "incident": incident}

    def get_incidents(self, limit: int = 100) -> List[Dict[str, Any]]:
        if self.db:
            try:
                rows = self.db.get_incidents(limit)
                if rows:
                    return rows
            except Exception as e:
                logger.warning(f"incident lookup failed: {e}")
        return self.incidents[-limit:]

    # ---- background loop ----
    async def start(self) -> None:
        if self._running:
            return
        self.load_targets()
        self.load_policy()
        self._running = True
        self._task = asyncio.create_task(self._loop())
        logger.info(f"self-healing loop started (every {self.interval}s)")

    async def _loop(self) -> None:
        while self._running:
            try:
                await self.run_cycle()
            except Exception as e:
                logger.error(f"healing cycle error: {e}")
            await asyncio.sleep(self.interval)

    async def stop(self) -> None:
        self._running = False
        if self._task:
            self._task.cancel()
            self._task = None


# ---- recovery actions: each one really touches infrastructure ----
# signature: async (engine, target, failure) -> (recovered: bool, detail: str)

async def _settle(driver, ref: str, tries: int = 4, gap: float = 1.5) -> bool:
    for _ in range(tries):
        await asyncio.sleep(gap)
        if driver.is_running(ref):
            return True
    return False


async def _action_restart(engine, t: Target, failure: str) -> Tuple[bool, str]:
    driver = engine.driver_for(t)
    ok, detail = driver.restart(t.container)
    if not ok:
        return False, detail
    return await _settle(driver, t.container), detail


async def _action_recreate(engine, t: Target, failure: str) -> Tuple[bool, str]:
    driver = engine.driver_for(t)
    ok, detail = driver.recreate(t.container, image=t.last_good_image)
    if not ok:
        return False, detail
    return await _settle(driver, t.container), detail


async def _action_rollback(engine, t: Target, failure: str) -> Tuple[bool, str]:
    driver = engine.driver_for(t)
    if not t.last_good_image:
        return False, "no known-good image to roll back to"
    ok, detail = driver.recreate(t.container, image=t.last_good_image)
    if not ok:
        return False, detail
    return await _settle(driver, t.container), f"rolled back to {t.last_good_image}"


async def _action_scale(engine, t: Target, failure: str) -> Tuple[bool, str]:
    driver = engine.driver_for(t)
    image = t.last_good_image
    if not image:
        info = driver.inspect(t.container)
        image = info.get("image")
    if not image:
        return False, "no image to scale from"
    current = driver.list_replicas(t.container)
    if len(current) >= max(0, t.max_replicas - 1):
        return False, f"already at replica cap ({t.max_replicas})"
    index = len(current) + 1
    ok, detail = driver.scale(t.container, image, index)
    if not ok:
        return False, detail
    replica = f"{t.container}-replica-{index}"
    return await _settle(driver, replica), detail


async def _action_quarantine(engine, t: Target, failure: str) -> Tuple[bool, str]:
    driver = engine.driver_for(t)
    ok, detail = driver.stop(t.container)
    return ok, detail


def _severity(outcome: str) -> str:
    if outcome == "quarantined":
        return "critical"
    if outcome.endswith("_failed") or outcome == "driver_unavailable":
        return "warning"
    if outcome in ("muted", "deferred", "no_action"):
        return "low"
    return "info"


def _promql_scalar(data: Dict[str, Any]) -> Optional[float]:
    """Pull a single number out of a Prometheus /api/v1/query response."""
    if not isinstance(data, dict) or data.get("status") != "success":
        return None
    result = data.get("data", {}).get("result")
    rtype = data.get("data", {}).get("resultType")
    try:
        if rtype == "scalar" and result:
            return float(result[1])
        if rtype in ("vector", "matrix") and result:
            first = result[0]
            value = first.get("value") or (first.get("values") or [None])[-1]
            return float(value[1]) if value else None
    except (ValueError, TypeError, KeyError, IndexError):
        return None
    return None
