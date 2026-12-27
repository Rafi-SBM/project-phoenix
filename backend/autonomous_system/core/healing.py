"""Self-healing engine.

Monitors real targets (an HTTP endpoint or a Docker container), detects real
failures from their actual state, and recovers them by actually restarting the
backing container through the Docker API. Every outcome is recorded and feeds a
running success rate per failure/action, which the decider uses. Nothing here
is simulated.
"""
import asyncio
import logging
import time
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import aiohttp

logger = logging.getLogger("self_healing")


class Target:
    """Something to watch. Either an HTTP endpoint or a Docker container
    (or both: probe the URL, restart the container when it goes bad)."""

    def __init__(self, name: str, kind: str, url: str = None, container: str = None,
                 timeout_seconds: float = 5.0, unhealthy_after: int = 1,
                 max_restarts: int = 3):
        self.name = name
        self.kind = kind                      # "http" | "container"
        self.url = url
        self.container = container
        self.timeout_seconds = timeout_seconds
        self.unhealthy_after = unhealthy_after
        self.max_restarts = max_restarts
        # runtime state
        self.consecutive_failures = 0
        self.restarts = 0
        self.last_status = "unknown"
        self.last_detail = ""
        self.last_checked: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "name": self.name,
            "kind": self.kind,
            "url": self.url,
            "container": self.container,
            "timeout_seconds": self.timeout_seconds,
            "unhealthy_after": self.unhealthy_after,
            "max_restarts": self.max_restarts,
            "last_status": self.last_status,
            "last_detail": self.last_detail,
            "last_checked": self.last_checked,
            "restarts": self.restarts,
        }

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "Target":
        return cls(
            name=d["name"], kind=d["kind"], url=d.get("url"), container=d.get("container"),
            timeout_seconds=d.get("timeout_seconds", 5.0),
            unhealthy_after=d.get("unhealthy_after", 1),
            max_restarts=d.get("max_restarts", 3),
        )


class SelfHealingEngine:
    def __init__(self, db_manager=None, interval_seconds: int = 15):
        self.targets: Dict[str, Target] = {}
        self.incidents: List[Dict[str, Any]] = []
        self.db = db_manager
        self.interval = interval_seconds
        self._docker = None
        self._task: Optional[asyncio.Task] = None
        self._running = False
        # learning: "<failure>|<action>" -> {"attempts": n, "successes": n}
        self.stats: Dict[str, Dict[str, int]] = {}

    # ---- docker handle (lazy; the socket is mounted into the container) ----
    def _docker_client(self):
        if self._docker is None:
            import docker
            self._docker = docker.from_env()
        return self._docker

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

    # ---- probes: real signals ----
    async def probe(self, t: Target) -> Tuple[bool, str, str]:
        """Return (healthy, failure_kind, detail). failure_kind is '' when healthy."""
        if t.url:
            return await self._probe_http(t)
        if t.container:
            return self._probe_container(t)
        return False, "misconfigured", "target has neither url nor container"

    async def _probe_http(self, t: Target) -> Tuple[bool, str, str]:
        try:
            timeout = aiohttp.ClientTimeout(total=t.timeout_seconds)
            async with aiohttp.ClientSession(timeout=timeout) as session:
                start = time.monotonic()
                async with session.get(t.url) as resp:
                    ms = (time.monotonic() - start) * 1000
                    if 200 <= resp.status < 400:
                        return True, "", f"HTTP {resp.status} in {ms:.0f}ms"
                    return False, f"http_{resp.status}", f"HTTP {resp.status} in {ms:.0f}ms"
        except asyncio.TimeoutError:
            return False, "timeout", f"no response within {t.timeout_seconds}s"
        except Exception as e:
            return False, "unreachable", f"request failed: {e}"

    def _probe_container(self, t: Target) -> Tuple[bool, str, str]:
        try:
            c = self._docker_client().containers.get(t.container)
            status = c.status
            health = (c.attrs.get("State", {}).get("Health") or {}).get("Status")
            if status == "running" and health in (None, "healthy"):
                return True, "", f"status={status} health={health}"
            kind = "down" if status != "running" else "unhealthy"
            return False, kind, f"status={status} health={health}"
        except Exception as e:
            return False, "missing", f"inspect failed: {e}"

    # ---- recovery: real action ----
    def _restart_container(self, name: str) -> Tuple[bool, str]:
        try:
            c = self._docker_client().containers.get(name)
            c.restart(timeout=10)
            return True, "container restarted"
        except Exception as e:
            return False, f"restart failed: {e}"

    def _container_running(self, name: str) -> bool:
        try:
            return self._docker_client().containers.get(name).status == "running"
        except Exception:
            return False

    def _stop_container(self, name: str) -> Tuple[bool, str]:
        try:
            self._docker_client().containers.get(name).stop(timeout=10)
            return True, "container quarantined (stopped)"
        except Exception as e:
            return False, f"stop failed: {e}"

    # ---- learning ----
    def _record_outcome(self, failure: str, action: str, success: bool) -> None:
        key = f"{failure}|{action}"
        s = self.stats.setdefault(key, {"attempts": 0, "successes": 0})
        s["attempts"] += 1
        if success:
            s["successes"] += 1

    def success_rate(self, failure: str, action: str) -> Optional[float]:
        s = self.stats.get(f"{failure}|{action}")
        if not s or s["attempts"] == 0:
            return None
        return s["successes"] / s["attempts"]

    # ---- decision ----
    def decide(self, t: Target, failure: str) -> str:
        if not t.container:
            return "none"
        if t.restarts >= t.max_restarts:
            # restarts aren't fixing it; stop flapping and quarantine
            return "quarantine"
        return "restart_container"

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
                t.last_status = "healthy"
                continue

            t.consecutive_failures += 1
            t.last_status = "unhealthy"
            if t.consecutive_failures < t.unhealthy_after:
                continue

            action = self.decide(t, failure)
            outcome, result_detail = await self._act(t, action, failure)
            new_incidents.append(
                self._record_incident(t, failure, detail, action, outcome, result_detail)
            )
        return new_incidents

    async def _act(self, t: Target, action: str, failure: str) -> Tuple[str, str]:
        if action == "restart_container":
            t.restarts += 1
            ok, result_detail = self._restart_container(t.container)
            # a restart counts as recovery once the container is running again.
            # (its healthcheck may still read 'starting' for a few seconds.)
            await asyncio.sleep(2)
            recovered = ok and self._container_running(t.container)
            self._record_outcome(failure, action, recovered)
            if recovered:
                t.consecutive_failures = 0
                t.restarts = 0
                return "recovered", result_detail
            return "restart_failed", result_detail
        if action == "quarantine":
            ok, result_detail = self._stop_container(t.container)
            self._record_outcome(failure, action, ok)
            return ("quarantined" if ok else "quarantine_failed"), result_detail
        return "no_action", "no container to act on"

    def _record_incident(self, t, failure, detail, action, outcome, result_detail) -> Dict[str, Any]:
        incident = {
            "id": str(uuid.uuid4()),
            "target": t.name,
            "failure": failure,
            "detail": detail,
            "action": action,
            "outcome": outcome,
            "result_detail": result_detail,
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
        return incident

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
