"""Incident alerting.

Fans each incident out to registered webhooks over real HTTP. The payload is
Slack-shaped (a `text` field plus the raw incident) so it drops straight into a
Slack/Mattermost incoming webhook, but it's just JSON any receiver can read.
Posting never blocks the healing loop — it's scheduled on the event loop and
failures are logged, not raised.
"""
import asyncio
import logging
from typing import Dict, List

import aiohttp

logger = logging.getLogger("healing.alerting")


class AlertManager:
    def __init__(self, db_manager=None, timeout_seconds: float = 5.0):
        self.db = db_manager
        self.timeout = timeout_seconds
        self.webhooks: Dict[str, str] = {}

    def load(self) -> None:
        if not self.db:
            return
        try:
            for row in self.db.get_all_webhooks():
                self.webhooks[row["name"]] = row["url"]
        except Exception as e:
            logger.warning(f"could not load webhooks: {e}")

    def add(self, name: str, url: str) -> None:
        self.webhooks[name] = url
        if self.db:
            try:
                self.db.save_webhook(name, url)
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

    def list(self) -> List[Dict[str, str]]:
        return [{"name": n, "url": u} for n, u in self.webhooks.items()]

    def dispatch(self, incident: Dict) -> None:
        """Schedule a post to every webhook. Safe to call from the loop."""
        if not self.webhooks:
            return
        payload = self._payload(incident)
        try:
            loop = asyncio.get_running_loop()
            loop.create_task(self._broadcast(payload))
        except RuntimeError:
            # no running loop (e.g. a sync caller); send inline
            try:
                asyncio.run(self._broadcast(payload))
            except Exception as e:
                logger.warning(f"alert dispatch failed: {e}")

    def _payload(self, incident: Dict) -> Dict:
        text = (f":rotating_light: [{incident.get('target')}] "
                f"{incident.get('failure')} → {incident.get('action')} "
                f"({incident.get('outcome')})")
        return {"text": text, "incident": incident}

    async def _broadcast(self, payload: Dict) -> None:
        timeout = aiohttp.ClientTimeout(total=self.timeout)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            for name, url in list(self.webhooks.items()):
                try:
                    async with session.post(url, json=payload) as resp:
                        if resp.status >= 400:
                            logger.warning(f"webhook '{name}' returned {resp.status}")
                except Exception as e:
                    logger.warning(f"webhook '{name}' post failed: {e}")
