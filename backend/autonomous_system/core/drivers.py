"""Infrastructure drivers for the healing engine.

A driver is the thing that actually touches infrastructure: it inspects a
workload, reads its resource use, and carries out recovery moves (restart,
stop, recreate, scale, rollback). The engine only ever talks to this interface,
so the same loop can drive Docker locally and Kubernetes where a cluster is
reachable.

The Docker driver is the real, exercised path. The Kubernetes driver is real
code against the official client but only wakes up when a cluster is actually
configured; with none reachable it refuses loudly instead of pretending.
"""
import logging
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("healing.drivers")


class DriverUnavailable(RuntimeError):
    """Raised when a driver's backend isn't reachable."""


class ContainerDriver:
    """What every driver has to be able to do."""

    name = "base"

    def inspect(self, ref: str) -> Dict[str, Any]:
        """Return {exists, status, health, image}. status is 'running' etc."""
        raise NotImplementedError

    def stats(self, ref: str) -> Dict[str, float]:
        """Return {cpu_percent, mem_percent}. Empty dict if unavailable."""
        raise NotImplementedError

    def restart(self, ref: str) -> Tuple[bool, str]:
        raise NotImplementedError

    def stop(self, ref: str) -> Tuple[bool, str]:
        raise NotImplementedError

    def start(self, ref: str) -> Tuple[bool, str]:
        raise NotImplementedError

    def recreate(self, ref: str, image: Optional[str] = None) -> Tuple[bool, str]:
        raise NotImplementedError

    def scale(self, ref: str, image: str, index: int) -> Tuple[bool, str]:
        raise NotImplementedError

    def list_replicas(self, ref: str) -> List[str]:
        raise NotImplementedError

    def is_running(self, ref: str) -> bool:
        try:
            return self.inspect(ref).get("status") == "running"
        except Exception:
            return False


class DockerDriver(ContainerDriver):
    """Drives real containers through the Docker API."""

    name = "docker"

    def __init__(self):
        self._client = None

    def client(self):
        if self._client is None:
            import docker
            try:
                self._client = docker.from_env()
                self._client.ping()
            except Exception as e:
                raise DriverUnavailable(f"docker not reachable: {e}")
        return self._client

    def _get(self, ref: str):
        return self.client().containers.get(ref)

    def inspect(self, ref: str) -> Dict[str, Any]:
        try:
            c = self._get(ref)
        except Exception as e:
            return {"exists": False, "status": "missing", "health": None, "image": None,
                    "detail": str(e)}
        state = c.attrs.get("State", {})
        health = (state.get("Health") or {}).get("Status")
        image = c.image.tags[0] if c.image and c.image.tags else c.attrs.get("Config", {}).get("Image")
        return {"exists": True, "status": c.status, "health": health, "image": image}

    def stats(self, ref: str) -> Dict[str, float]:
        try:
            raw = self._get(ref).stats(stream=False)
        except Exception as e:
            logger.debug(f"stats read failed for {ref}: {e}")
            return {}
        return {"cpu_percent": _cpu_percent(raw), "mem_percent": _mem_percent(raw)}

    def restart(self, ref: str) -> Tuple[bool, str]:
        try:
            self._get(ref).restart(timeout=10)
            return True, "container restarted"
        except Exception as e:
            return False, f"restart failed: {e}"

    def stop(self, ref: str) -> Tuple[bool, str]:
        try:
            self._get(ref).stop(timeout=10)
            return True, "container stopped"
        except Exception as e:
            return False, f"stop failed: {e}"

    def start(self, ref: str) -> Tuple[bool, str]:
        try:
            self._get(ref).start()
            return True, "container started"
        except Exception as e:
            return False, f"start failed: {e}"

    def recreate(self, ref: str, image: Optional[str] = None) -> Tuple[bool, str]:
        # keep the old container's image, ports and name, swap the body.
        try:
            client = self.client()
            old = client.containers.get(ref)
            cfg = old.attrs
            use_image = image or (old.image.tags[0] if old.image and old.image.tags
                                  else cfg.get("Config", {}).get("Image"))
            ports = _port_bindings(cfg)
            env = cfg.get("Config", {}).get("Env", [])
            run_kwargs = dict(name=ref, detach=True, ports=ports, environment=env)
            healthcheck = _healthcheck(cfg)
            if healthcheck:
                run_kwargs["healthcheck"] = healthcheck
            restart = _restart_policy(cfg)
            if restart:
                run_kwargs["restart_policy"] = restart
            old.remove(force=True)
            client.containers.run(use_image, **run_kwargs)
            return True, f"recreated from {use_image}"
        except Exception as e:
            return False, f"recreate failed: {e}"

    def scale(self, ref: str, image: str, index: int) -> Tuple[bool, str]:
        replica = f"{ref}-replica-{index}"
        try:
            client = self.client()
            existing = [c for c in client.containers.list(all=True) if c.name == replica]
            for c in existing:
                c.remove(force=True)
            client.containers.run(image, name=replica, detach=True)
            return True, f"started replica {replica}"
        except Exception as e:
            return False, f"scale failed: {e}"

    def list_replicas(self, ref: str) -> List[str]:
        prefix = f"{ref}-replica-"
        try:
            return [c.name for c in self.client().containers.list(all=True)
                    if c.name.startswith(prefix)]
        except Exception:
            return []


class KubernetesDriver(ContainerDriver):
    """Drives workloads on a real cluster. Restart deletes the pod so the
    deployment reschedules it; scale patches the replica count. Only usable
    where kube config (or in-cluster creds) actually resolves — otherwise every
    call refuses rather than faking a result. Untested without a live cluster."""

    name = "kubernetes"

    def __init__(self, namespace: str = "default"):
        self.namespace = namespace
        self._apps = None
        self._core = None

    def _load(self):
        if self._apps is not None:
            return
        try:
            from kubernetes import client, config
        except ImportError as e:
            raise DriverUnavailable(f"kubernetes client not installed: {e}")
        try:
            try:
                config.load_incluster_config()
            except Exception:
                config.load_kube_config()
        except Exception as e:
            raise DriverUnavailable(f"no reachable cluster: {e}")
        self._apps = client.AppsV1Api()
        self._core = client.CoreV1Api()

    def inspect(self, ref: str) -> Dict[str, Any]:
        self._load()
        d = self._apps.read_namespaced_deployment(ref, self.namespace)
        ready = d.status.ready_replicas or 0
        want = d.spec.replicas or 0
        status = "running" if ready >= want and want > 0 else "down"
        image = d.spec.template.spec.containers[0].image
        return {"exists": True, "status": status, "health": None, "image": image,
                "ready": ready, "desired": want}

    def stats(self, ref: str) -> Dict[str, float]:
        # needs metrics-server; left to the caller's cluster
        return {}

    def restart(self, ref: str) -> Tuple[bool, str]:
        self._load()
        pods = self._core.list_namespaced_pod(self.namespace, label_selector=f"app={ref}")
        for p in pods.items:
            self._core.delete_namespaced_pod(p.metadata.name, self.namespace)
        return True, f"deleted {len(pods.items)} pod(s) for reschedule"

    def stop(self, ref: str) -> Tuple[bool, str]:
        return self._patch_replicas(ref, 0)

    def start(self, ref: str) -> Tuple[bool, str]:
        return self._patch_replicas(ref, 1)

    def recreate(self, ref: str, image: Optional[str] = None) -> Tuple[bool, str]:
        return self.restart(ref)

    def scale(self, ref: str, image: str, index: int) -> Tuple[bool, str]:
        self._load()
        d = self._apps.read_namespaced_deployment(ref, self.namespace)
        return self._patch_replicas(ref, (d.spec.replicas or 1) + 1)

    def list_replicas(self, ref: str) -> List[str]:
        self._load()
        pods = self._core.list_namespaced_pod(self.namespace, label_selector=f"app={ref}")
        return [p.metadata.name for p in pods.items]

    def _patch_replicas(self, ref: str, n: int) -> Tuple[bool, str]:
        self._load()
        self._apps.patch_namespaced_deployment_scale(
            ref, self.namespace, {"spec": {"replicas": n}})
        return True, f"scaled {ref} to {n}"


_DRIVERS: Dict[str, ContainerDriver] = {}


def get_driver(name: str = "docker") -> ContainerDriver:
    """Shared driver instance per backend. Docker unless told otherwise."""
    name = (name or "docker").lower()
    if name not in _DRIVERS:
        if name == "kubernetes":
            import os
            _DRIVERS[name] = KubernetesDriver(os.getenv("K8S_NAMESPACE", "default"))
        else:
            _DRIVERS[name] = DockerDriver()
    return _DRIVERS[name]


def _cpu_percent(raw: Dict[str, Any]) -> float:
    try:
        cpu = raw["cpu_stats"]
        pre = raw["precpu_stats"]
        cpu_delta = cpu["cpu_usage"]["total_usage"] - pre["cpu_usage"]["total_usage"]
        sys_delta = cpu.get("system_cpu_usage", 0) - pre.get("system_cpu_usage", 0)
        online = cpu.get("online_cpus") or len(cpu["cpu_usage"].get("percpu_usage") or [1])
        if sys_delta > 0 and cpu_delta >= 0:
            return round((cpu_delta / sys_delta) * online * 100.0, 2)
    except (KeyError, TypeError, ZeroDivisionError):
        pass
    return 0.0


def _mem_percent(raw: Dict[str, Any]) -> float:
    try:
        mem = raw["memory_stats"]
        usage = mem["usage"] - (mem.get("stats", {}).get("cache", 0) or 0)
        limit = mem.get("limit", 0)
        if limit > 0:
            return round(usage / limit * 100.0, 2)
    except (KeyError, TypeError, ZeroDivisionError):
        pass
    return 0.0


def _healthcheck(cfg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    hc = (cfg.get("Config", {}) or {}).get("Healthcheck") or {}
    test = hc.get("Test")
    if not test or test == ["NONE"]:
        return None
    out = {"test": test}
    for src, dst in (("Interval", "interval"), ("Timeout", "timeout"),
                     ("Retries", "retries"), ("StartPeriod", "start_period")):
        if hc.get(src):
            out[dst] = hc[src]
    return out


def _restart_policy(cfg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    rp = (cfg.get("HostConfig", {}) or {}).get("RestartPolicy") or {}
    name = rp.get("Name")
    if not name or name == "no":
        return None
    return {"Name": name, "MaximumRetryCount": rp.get("MaximumRetryCount", 0)}


def _port_bindings(cfg: Dict[str, Any]) -> Dict[str, Any]:
    out = {}
    bindings = (cfg.get("HostConfig", {}) or {}).get("PortBindings") or {}
    for container_port, hosts in bindings.items():
        if hosts:
            out[container_port] = hosts[0].get("HostPort")
    return out
