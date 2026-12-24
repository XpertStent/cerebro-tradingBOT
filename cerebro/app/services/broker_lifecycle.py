"""Lifecycle helpers for read-only broker maintenance (no order submission)."""
import json
import logging
import subprocess
import sys
import socket
import threading
import time

logger = logging.getLogger(__name__)


def broker_port_ready(host, port):
    """Avoid opening a new SDK session just to probe the local listener."""
    if host in ("127.0.0.1", "localhost", "::1"):
        readable = False
        for path in ("/proc/net/tcp", "/proc/net/tcp6"):
            try:
                with open(path, encoding="ascii") as table:
                    rows = table.readlines()[1:]
                readable = True
            except OSError:
                continue
            for row in rows:
                fields = row.split()
                if len(fields) >= 4 and fields[3] == "0A":
                    if fields[1].rsplit(":", 1)[-1] == f"{int(port):04X}":
                        return True
        if readable:
            return False
    try:
        with socket.create_connection((host, port), timeout=1):
            return True
    except OSError:
        return False


def query_broker_status(host, port, *, timeout=8):
    """Isolate SDK initialization: its synchronous constructor can hang before login.

    Only a read-only global state request runs in the child, never an order.
    subprocess.run kills and reaps the child on timeout.
    """
    try:
        result = subprocess.run(
            [sys.executable, "-m", "app.services.broker_status_probe", host, str(port)],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
            timeout=timeout, check=True,
        )
        for line in reversed(result.stdout.splitlines()):
            if line.startswith("BROKER_STATUS "):
                status = json.loads(line[len("BROKER_STATUS "):])
                if isinstance(status, dict) and status.get("connected") is True:
                    return status
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    return None


class BrokerReadiness:
    """One bounded, read-only probe loop; callers never wait on the SDK."""

    def __init__(self, host, port, *, probe=query_broker_status,
                 listener=broker_port_ready, interval=10, max_age=30):
        self.host = host
        self.port = port
        self.probe = probe
        self.listener = listener
        self.interval = interval
        self.max_age = max_age
        self.stop_event = threading.Event()
        self.lock = threading.Lock()
        self.thread = None
        self._status = None
        self._updated = 0

    def start(self):
        if self.thread and self.thread.is_alive():
            raise RuntimeError("Broker readiness loop is already running")
        with self.lock:
            self._status = None
            self._updated = 0
        self.stop_event.clear()
        self.thread = threading.Thread(target=self._run, name="broker-readiness", daemon=True)
        self.thread.start()

    def _run(self):
        last = None
        while not self.stop_event.is_set():
            status = None
            try:
                if self.listener(self.host, self.port):
                    status = self.probe(self.host, self.port)
            except Exception:
                logger.debug("Broker readiness probe failed", exc_info=True)
            with self.lock:
                self._status = status
                self._updated = time.monotonic()
            state = (bool(status and status.get("quote_server")),
                     bool(status and status.get("trade_server")))
            if state != last:
                logger.info("OpenD authentication: quote=%s trade=%s", *state)
                last = state
            if self.stop_event.wait(self.interval):
                return

    def status(self):
        with self.lock:
            if (not self.stop_event.is_set() and self._status is not None
                    and time.monotonic() - self._updated <= self.max_age):
                return dict(self._status)
        return {
            "connected": False, "quote_server": False, "trade_server": False,
            "program_status": "Waiting for OpenD login",
        }

    def quote_ready(self):
        return self.status().get("quote_server") is True

    def trade_ready(self):
        return self.status().get("trade_server") is True

    def stop(self, timeout=10):
        self.stop_event.set()
        if self.thread:
            self.thread.join(timeout)
            if self.thread.is_alive():
                logger.warning("Broker readiness probe still stopping")
                return False
        return True


class BrokerWorkers:
    """Track read-only maintenance workers and interrupt their retry waits."""

    def __init__(self, ready, *, retry_initial=5, retry_max=60):
        self.ready = ready
        self.retry_initial = retry_initial
        self.retry_max = retry_max
        self.stop_event = threading.Event()
        self.threads = []

    def start(self, jobs):
        if any(thread.is_alive() for thread in self.threads):
            raise RuntimeError("Broker maintenance workers are already running")
        self.stop_event.clear()
        self.threads = []
        for name, job, interval, *checks in jobs:
            ready = checks[0] if checks else self.ready
            thread = threading.Thread(
                target=self._run, args=(name, job, interval, ready),
                name=name, daemon=True,
            )
            self.threads.append(thread)
            thread.start()

    def _run(self, name, job, interval, ready):
        delay = self.retry_initial
        waiting = False
        while not self.stop_event.is_set():
            try:
                if not ready():
                    if not waiting:
                        logger.info("%s waiting for OpenD authentication", name)
                    waiting = True
                elif not self.stop_event.is_set():
                    job()
                    if waiting:
                        logger.info("%s recovered", name)
                    waiting = False
                    delay = self.retry_initial
                    if interval is None or self.stop_event.wait(interval):
                        return
                    continue
            except Exception:
                if not waiting:
                    logger.warning("%s unavailable; retrying with backoff", name)
                waiting = True
            if self.stop_event.wait(delay):
                return
            delay = min(delay * 2, self.retry_max)

    def stop(self, timeout=10):
        self.stop_event.set()
        deadline = time.monotonic() + timeout
        for thread in self.threads:
            thread.join(max(0, deadline - time.monotonic()))
        pending = [thread.name for thread in self.threads if thread.is_alive()]
        if pending:
            logger.warning("Broker maintenance still blocked during shutdown: %s",
                           ", ".join(pending))
        return pending
