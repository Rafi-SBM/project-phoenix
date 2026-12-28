"""Incident alerting.

Fans each incident out to registered webhooks over real HTTP. A webhook can
filter by minimum severity and by failure kind, so a Slack channel can ask for
just the criticals. Repeats of the same incident are suppressed inside a dedupe
window so a flapping target doesn't spam. The payload is Slack-shaped (a `text`
field plus the raw incident) but it's just JSON any receiver can read. Posting
never blocks the healing loop — it's scheduled on the event loop and failures
are logged, not raised.
"""
import asyncio
import logging
import os
import time
from typing import Dict, List, Optional

import aiohttp

logger = logging.getLogger("healing.alerting")

_SEVERITY_ORDER = {"low": 0, "info": 1, "warning": 2, "critical": 3}


def _rank(severity: str) -> int:
    return _SEVERITY_ORDER.get(severity, 1)


class AlertManager:
    def __init__(self, db_manager=None, timeout_seconds: float = 5.0):
        self.db = db_manager
        self.timeout = timeout_seconds
        # name -> {"url", "min_severity", "failures"}
        self.webhooks: Dict[str, Dict] = {}
        self.dedup_seconds = int(os.getenv("HEALING_ALERT_DEDUP_SECONDS", "300"))
        self._last_sent: Dict[str, float] = {}

    def load(self) -> None:
        if not self.db:
            return
        try:
            for row in self.db.get_all_webhooks():
                self.webhooks[row["name"]] = {
                    "url": row["url"],
                    "min_severity": row.get("min_severity") or "info",
                    "failures": row.get("failures") or [],
                }
        except Exception as e:
            logger.warning(f"could not load webhooks: {e}")

    def add(self, name: str, url: str, min_severity: str = "info",
            failures: Optional[List[str]] = None) -> None:
        failures = failures or []
        self.webhooks[name] = {"url": url, "min_severity": min_severity, "failures": failures}
        if self.db:
            try:
                self.db.save_webhook(name, url, min_severity, failures)
            except Exception as e:
                logger.warning(f"webhook not persisted: {e}")

    def remove(self, name: str) -> bool:
        existed = self.webhooks.pop(name, None) is not None
        if self.db:
            try:
                self.db.delete_webhook(name)
            except Exception as e:
                logger.warning(f"webhook delete not persisted: {e}")
        return existed

    def list(self) -> List[Dict]:
        return [{"name": n, **cfg} for n, cfg in self.webhooks.items()]

    def _wants(self, cfg: Dict, incident: Dict) -> bool:
        if _rank(incident.get("severity", "info")) < _rank(cfg.get("min_severity", "info")):
            return False
        failures = cfg.get("failures") or []
        if failures and incident.get("failure") not in failures:
            return False
        return True

    def _deduped(self, name: str, incident: Dict) -> bool:
        if self.dedup_seconds <= 0:
            return False
        key = f"{name}|{incident.get('target')}|{incident.get('failure')}|{incident.get('outcome')}"
        now = time.time()
        last = self._last_sent.get(key)
        if last is not None and now - last < self.dedup_seconds:
            return True
        self._last_sent[key] = now
        return False

    def dispatch(self, incident: Dict) -> None:
        """Schedule posts to the webhooks that want this incident."""
        recipients = [(n, c["url"]) for n, c in self.webhooks.items()
                      if self._wants(c, incident) and not self._deduped(n, incident)]
        if not recipients:
            return
        payload = self._payload(incident)
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self._broadcast(recipients, payload))
        except RuntimeError:
            try:
                asyncio.run(self._broadcast(recipients, payload))
            except Exception as e:
                logger.warning(f"alert dispatch failed: {e}")

    def _payload(self, incident: Dict) -> Dict:
        text = (f"[{incident.get('severity', 'info').upper()}] "
                f"[{incident.get('target')}] {incident.get('failure')} → "
                f"{incident.get('action')} ({incident.get('outcome')})")
        return {"text": text, "incident": incident}

    async def _broadcast(self, recipients: List, payload: Dict) -> None:
        timeout = aiohttp.ClientTimeout(total=self.timeout)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            for name, url in recipients:
                try:
                    async with session.post(url, json=payload) as resp:
                        if resp.status >= 400:
                            logger.warning(f"webhook '{name}' returned {resp.status}")
                except Exception as e:
                    logger.warning(f"webhook '{name}' post failed: {e}")
