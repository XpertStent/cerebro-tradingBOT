"""Lifecycle helpers for read-only broker maintenance (no order submission)."""
import logging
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
        for name, job, interval in jobs:
            thread = threading.Thread(
                target=self._run, args=(name, job, interval),
                name=name, daemon=True,
            )
            self.threads.append(thread)
            thread.start()

    def _run(self, name, job, interval):
        delay = self.retry_initial
        waiting = False
        while not self.stop_event.is_set():
            try:
                if not self.ready():
                    if not waiting:
                        logger.info("%s waiting for OpenD API listener", name)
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
