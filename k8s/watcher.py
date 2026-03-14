"""
k8s/watcher.py — Kubernetes CrashLoop Event Watcher
=====================================================
Connects to the K8s API server and streams Pod events using a Watch.
When a pod enters CrashLoopBackOff state, it POSTs to the agent server's
/trigger endpoint to start an automated fix run.

Features:
  - Deduplication: won't trigger twice for the same deployment within 5 minutes
  - Reconnects automatically on watch timeout or connection drop
  - Structured JSON logging throughout

Run standalone:
    python -m k8s.watcher

Or alongside uvicorn (in a separate process/container).
"""

import json
import logging
import os
import time
from datetime import datetime, timedelta

import requests  # type: ignore
from kubernetes import client, config, watch  # type: ignore

# ─────────────────────────────────────────────────────────────────────────────
# Logging (structured JSON)
# ─────────────────────────────────────────────────────────────────────────────

class JsonFormatter(logging.Formatter):
    """Emit log records as single-line JSON objects."""
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts":      datetime.utcnow().isoformat() + "Z",
            "level":   record.levelname,
            "message": record.getMessage(),
        }
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload)


handler = logging.StreamHandler()
handler.setFormatter(JsonFormatter())
logger = logging.getLogger("k8s.watcher")
logger.addHandler(handler)
logger.setLevel(logging.INFO)


# ─────────────────────────────────────────────────────────────────────────────
# Configuration
# ─────────────────────────────────────────────────────────────────────────────

AGENT_TRIGGER_URL = os.getenv("AGENT_TRIGGER_URL", "http://localhost:8080/trigger")
DEDUP_WINDOW_SECS = int(os.getenv("DEDUP_WINDOW_SECS", "300"))   # 5 minutes
WATCH_TIMEOUT     = int(os.getenv("WATCH_TIMEOUT_SECS", "600"))  # 10 minutes per watch


# ─────────────────────────────────────────────────────────────────────────────
# Watcher
# ─────────────────────────────────────────────────────────────────────────────

class CrashLoopWatcher:
    """Watches K8s pod events and triggers the agent on CrashLoopBackOff."""

    def __init__(self) -> None:
        # {"{namespace}/{deployment}": datetime} — tracks last trigger time
        self._triggered: dict[str, datetime] = {}

    def run(self) -> None:
        """Main entry point — loads kubeconfig and enters the watch loop."""
        try:
            config.load_incluster_config()    # inside a pod
            logger.info("Loaded in-cluster kubeconfig")
        except config.ConfigException:
            config.load_kube_config()         # local dev
            logger.info("Loaded local kubeconfig")

        v1 = client.CoreV1Api()
        logger.info("Starting CrashLoopBackOff watch")

        while True:
            try:
                self._watch_pods(v1)
            except Exception as exc:
                logger.error(f"Watch loop error, restarting in 10s: {exc}")
                time.sleep(10)

    def _watch_pods(self, v1: client.CoreV1Api) -> None:
        """Stream pod events and react to CrashLoopBackOff state changes."""
        w = watch.Watch()
        for event in w.stream(
            v1.list_pod_for_all_namespaces,
            timeout_seconds=WATCH_TIMEOUT,
        ):
            event_type = event["type"]          # ADDED | MODIFIED | DELETED
            pod        = event["object"]

            if event_type not in ("ADDED", "MODIFIED"):
                continue

            namespace = pod.metadata.namespace
            crash_containers = self._find_crashlooping_containers(pod)

            if not crash_containers:
                continue

            deployment = self._get_owner_deployment(pod)
            if not deployment:
                logger.info(f"Pod {pod.metadata.name} is crashing but has no Deployment owner")
                continue

            key = f"{namespace}/{deployment}"
            if self._is_deduplicated(key):
                logger.info(f"Skipping duplicate trigger for {key}")
                continue

            logger.info(f"CrashLoopBackOff detected: {key} | containers: {crash_containers}")
            self._trigger_agent(namespace, deployment)
            self._triggered[key] = datetime.utcnow()

    def _find_crashlooping_containers(self, pod) -> list[str]:
        """Return names of containers currently in CrashLoopBackOff."""
        crashing = []
        statuses = pod.status.container_statuses or []
        for cs in statuses:
            waiting = cs.state.waiting if cs.state else None
            if waiting and waiting.reason == "CrashLoopBackOff":
                crashing.append(cs.name)
        return crashing

    def _get_owner_deployment(self, pod) -> str | None:
        """
        Walk the owner references chain to find the Deployment name.
        Pod → ReplicaSet → Deployment
        """
        for ref in (pod.metadata.owner_references or []):
            if ref.kind == "ReplicaSet":
                # ReplicaSet name is typically deployment-name-<hash>
                # Strip the hash suffix to get the deployment name
                parts = ref.name.rsplit("-", 1)
                if len(parts) == 2:
                    return parts[0]
                return ref.name
            if ref.kind == "Deployment":
                return ref.name
        return None

    def _is_deduplicated(self, key: str) -> bool:
        """Return True if this deployment was triggered within the dedup window."""
        last = self._triggered.get(key)
        if last is None:
            return False
        return datetime.utcnow() - last < timedelta(seconds=DEDUP_WINDOW_SECS)

    def _trigger_agent(self, namespace: str, deployment: str) -> None:
        """POST to the agent server to start a fix run."""
        payload = {"namespace": namespace, "deployment": deployment}
        try:
            resp = requests.post(AGENT_TRIGGER_URL, json=payload, timeout=10)
            resp.raise_for_status()
            logger.info(f"Agent triggered for {namespace}/{deployment}: {resp.json()}")
        except requests.RequestException as exc:
            logger.error(f"Failed to trigger agent for {namespace}/{deployment}: {exc}")


# ─────────────────────────────────────────────────────────────────────────────
# Entrypoint
# ─────────────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    CrashLoopWatcher().run()
