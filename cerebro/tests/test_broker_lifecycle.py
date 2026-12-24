import pathlib
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "cerebro"))
from app.services.broker_lifecycle import BrokerReadiness, BrokerWorkers, broker_port_ready, query_broker_status


class BrokerLifecycleTests(unittest.TestCase):
    def test_waits_for_broker_and_recovers(self):
        ready = threading.Event()
        ran = threading.Event()
        workers = BrokerWorkers(ready.is_set, retry_initial=0.01, retry_max=0.03)
        try:
            workers.start([("warmup", ran.set, None)])
            self.assertFalse(ran.wait(0.05))
            ready.set()
            self.assertTrue(ran.wait(1))
            self.assertEqual(workers.stop(), [])
        finally:
            workers.stop()

    def test_retry_after_failure(self):
        ran = threading.Event()
        attempts = []
        def job():
            attempts.append(1)
            if len(attempts) == 1:
                raise RuntimeError("broker unavailable")
            ran.set()

        workers = BrokerWorkers(lambda: True, retry_initial=0.01, retry_max=0.03)
        try:
            workers.start([("history", job, None)])
            self.assertTrue(ran.wait(1))
            self.assertEqual(len(attempts), 2)
        finally:
            self.assertEqual(workers.stop(), [])

    def test_shutdown_interrupts_long_interval(self):
        ran = threading.Event()
        workers = BrokerWorkers(lambda: True)
        workers.start([("history", ran.set, 600)])
        try:
            self.assertTrue(ran.wait(1))
            self.assertEqual(workers.stop(timeout=1), [])
        finally:
            workers.stop()

    def test_shutdown_reports_blocked_worker(self):
        entered, release = threading.Event(), threading.Event()
        def job():
            entered.set()
            release.wait(5)
        workers = BrokerWorkers(lambda: True)
        workers.start([("blocked", job, None)])
        try:
            self.assertTrue(entered.wait(1))
            self.assertEqual(workers.stop(timeout=0.01), ["blocked"])
            with self.assertRaises(RuntimeError):
                workers.start([])
        finally:
            release.set()
            self.assertEqual(workers.stop(timeout=1), [])

    def test_listening_is_not_authenticated_and_recovers(self):
        authenticated = threading.Event()
        trade_authenticated = threading.Event()
        quote_job, trade_job = threading.Event(), threading.Event()
        def probe(host, port):
            return {"connected": True, "quote_server": authenticated.is_set(),
                    "trade_server": trade_authenticated.is_set(), "program_status": "TEST"}

        readiness = BrokerReadiness("127.0.0.1", 11111, probe=probe,
                                    listener=lambda *_: True, interval=0.01)
        workers = BrokerWorkers(readiness.quote_ready, retry_initial=0.01, retry_max=0.03)
        readiness.start()
        workers.start([("quotes", quote_job.set, None),
                       ("history", trade_job.set, None, readiness.trade_ready)])
        try:
            self.assertFalse(quote_job.wait(0.05))
            self.assertFalse(trade_job.is_set())
            authenticated.set()
            self.assertTrue(quote_job.wait(1))
            self.assertFalse(trade_job.is_set())
            trade_authenticated.set()
            self.assertTrue(trade_job.wait(1))
            authenticated.clear()
            trade_authenticated.clear()
            deadline = time.monotonic() + 1
            while readiness.quote_ready() and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertFalse(readiness.quote_ready())
            self.assertFalse(readiness.trade_ready())
        finally:
            self.assertTrue(readiness.stop())
            self.assertEqual(workers.stop(), [])
        self.assertFalse(readiness.quote_ready())

    def test_probe_timeout_is_not_ready(self):
        with patch("app.services.broker_lifecycle.subprocess.run",
                   side_effect=subprocess.TimeoutExpired("probe", 8)):
            self.assertIsNone(query_broker_status("127.0.0.1", 11111))

    def test_probe_parses_only_explicit_status(self):
        result = subprocess.CompletedProcess([], 0, stdout=
            'SDK log\nBROKER_STATUS {"connected":true,"quote_server":true,"trade_server":false}\n')
        with patch("app.services.broker_lifecycle.subprocess.run", return_value=result):
            self.assertEqual(query_broker_status("127.0.0.1", 11111)["trade_server"], False)

    def test_listener_probe(self):
        with socket.socket() as listener:
            listener.bind(("127.0.0.1", 0))
            port = listener.getsockname()[1]
            self.assertFalse(broker_port_ready("127.0.0.1", port))
            listener.listen()
            self.assertTrue(broker_port_ready("127.0.0.1", port))


class OpenDEntrypointTests(unittest.TestCase):
    def test_sigterm_uses_native_exit(self):
        # This test runs a fake broker, never a real OpenD or account.
        with socket.socket() as check:
            try:
                check.bind(("127.0.0.1", 22222))
            except OSError:
                self.skipTest("Fake broker control port already occupied")

        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            fake = root / "OpenD"
            fake.write_text(
                "#!" + sys.executable + "\n"
                "import pathlib, socket\n"
                "with socket.socket() as s:\n"
                "    s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)\n"
                "    s.bind(('127.0.0.1', 22222))\n"
                "    s.listen()\n"
                "    pathlib.Path('ready').touch()\n"
                "    conn, _ = s.accept()\n"
                "    with conn:\n"
                "        data = conn.makefile('rb').readline()\n"
                "    pathlib.Path('command').write_bytes(data)\n"
                "    assert data == b'exit\\r\\n'\n"
            )
            fake.chmod(0o755)
            process = subprocess.Popen(
                ["bash", str(ROOT / "entrypoint.sh")],
                cwd=root, stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                start_new_session=True,
            )
            try:
                deadline = time.monotonic() + 5
                while not (root / "ready").exists() and time.monotonic() < deadline:
                    if process.poll() is not None:
                        self.fail("Fake OpenD exited before readiness")
                    time.sleep(0.02)
                self.assertTrue((root / "ready").exists())
                process.send_signal(signal.SIGTERM)
                output, _ = process.communicate(timeout=8)
                self.assertEqual(process.returncode, 0, output.decode())
                self.assertEqual((root / "command").read_bytes(), b"exit\r\n")
            finally:
                if process.poll() is None:
                    import os
                    os.killpg(process.pid, signal.SIGKILL)
                    process.communicate(timeout=5)


if __name__ == "__main__":
    unittest.main()
