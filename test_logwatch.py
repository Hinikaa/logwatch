"""Unit and subprocess integration tests for logwatch."""

from http.server import BaseHTTPRequestHandler, HTTPServer
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest

import logwatch

SCRIPT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "logwatch.py")


class _WebhookRecorder(BaseHTTPRequestHandler):
    received: list[dict] = []

    def do_POST(self):
        length = int(self.headers.get("Content-Length", "0"))
        body = self.rfile.read(length).decode("utf-8")
        self.__class__.received.append(
            {
                "content_type": self.headers.get("Content-Type"),
                "payload": json.loads(body),
            }
        )
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, format, *args):
        return  # Silence HTTPServer stderr logs during test runs.


class TestLogwatchUnit(unittest.TestCase):
    def test_cooldown_limiter(self):
        limiter = logwatch.CooldownLimiter(10.0)
        self.assertTrue(limiter.allow(now=100.0))
        self.assertFalse(limiter.allow(now=105.0))
        self.assertFalse(limiter.allow(now=109.9))
        self.assertEqual(limiter.suppressed_count, 2)
        self.assertTrue(limiter.allow(now=110.0))
        self.assertEqual(limiter.suppressed_count, 2)

    def test_cooldown_zero_never_limits(self):
        limiter = logwatch.CooldownLimiter(0.0)
        for t in (1.0, 1.0, 1.0):
            self.assertTrue(limiter.allow(now=t))
        self.assertEqual(limiter.suppressed_count, 0)

    def test_match_line_patterns_and_exclusions(self):
        import re

        inc = [re.compile(r"ERROR"), re.compile(r"WARN")]
        exc = [re.compile(r"healthcheck"), re.compile(r"deprecated")]

        self.assertIsNotNone(logwatch.match_line("ERROR disk full", inc, exc))
        self.assertIsNotNone(logwatch.match_line("WARN cache cold", inc, exc))
        self.assertIsNone(logwatch.match_line("INFO all good", inc, exc))
        self.assertIsNone(logwatch.match_line("WARN /healthcheck timeout", inc, exc))
        self.assertIsNone(logwatch.match_line("ERROR deprecated endpoint", inc, exc))


class TestLogwatchCLI(unittest.TestCase):
    def _run(self, args, env_overrides=None, stdin_text=None):
        env = os.environ.copy()
        env.pop("NO_COLOR", None)
        env.pop("FORCE_COLOR", None)
        if env_overrides:
            env.update(env_overrides)
        return subprocess.run(
            [sys.executable, SCRIPT, *args],
            input=stdin_text,
            capture_output=True,
            text=True,
            env=env,
            timeout=10,
        )

    def test_help_and_version(self):
        help_res = self._run(["--help"])
        self.assertEqual(help_res.returncode, 0)
        self.assertIn("--pattern", help_res.stdout)
        self.assertIn("--exclude", help_res.stdout)
        self.assertIn("--cooldown", help_res.stdout)
        self.assertIn("--webhook", help_res.stdout)

        ver_res = self._run(["--version"])
        self.assertEqual(ver_res.returncode, 0)
        self.assertIn(logwatch.__version__, ver_res.stdout)

    def test_error_on_missing_file_invalid_regex_or_missing_pattern(self):
        missing = self._run(["/nonexistent/path/app.log", "ERROR"])
        self.assertNotEqual(missing.returncode, 0)
        self.assertIn("does not exist", missing.stderr)

        with tempfile.NamedTemporaryFile("w", delete=False) as tf:
            path = tf.name
        try:
            bad_regex = self._run([path, "[unclosed", "--once"])
            self.assertNotEqual(bad_regex.returncode, 0)
            self.assertIn("invalid pattern regex", bad_regex.stderr)

            no_pat = self._run([path, "--once"])
            self.assertNotEqual(no_pat.returncode, 0)
        finally:
            os.unlink(path)

    def test_repeatable_patterns_exclude_and_from_start_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_path = os.path.join(tmp, "app.log")
            with open(log_path, "w", encoding="utf-8") as f:
                f.write("INFO boot complete\n")
                f.write("WARN cache pressure at 82%\n")
                f.write("WARN /healthcheck slow\n")
                f.write("ERROR database timeout\n")
                f.write("ERROR ignored-noisy-probe\n")

            res = self._run(
                [
                    log_path,
                    "--from-start",
                    "--once",
                    "--pattern",
                    "ERROR",
                    "--pattern",
                    "WARN",
                    "--exclude",
                    "healthcheck",
                    "--exclude",
                    "noisy-probe",
                ]
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            lines = res.stdout.strip().splitlines()
            self.assertEqual(
                lines,
                [
                    "WARN cache pressure at 82%",
                    "ERROR database timeout",
                ],
            )

    def test_json_output_and_cooldown_field(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_path = os.path.join(tmp, "app.log")
            with open(log_path, "w", encoding="utf-8") as f:
                f.write("ERROR first failure\n")
                f.write("ERROR second failure\n")
                f.write("INFO normal\n")

            res = self._run(
                [
                    log_path,
                    "ERROR",
                    "--from-start",
                    "--once",
                    "--cooldown",
                    "60",
                    "--json",
                ]
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            records = [json.loads(line) for line in res.stdout.strip().splitlines()]
            self.assertEqual(len(records), 2)
            self.assertEqual(records[0]["line"], "ERROR first failure")
            self.assertEqual(records[0]["pattern"], "ERROR")
            self.assertEqual(records[0]["file"], log_path)
            self.assertTrue(records[0]["alerted"])
            self.assertIn("T", records[0]["timestamp"])
            self.assertEqual(records[1]["line"], "ERROR second failure")
            self.assertFalse(records[1]["alerted"])

    def test_no_color_and_no_color_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_path = os.path.join(tmp, "app.log")
            with open(log_path, "w", encoding="utf-8") as f:
                f.write("ERROR boom\n")

            res_flag = self._run(
                [log_path, "ERROR", "--from-start", "--once", "--no-color"],
                env_overrides={"FORCE_COLOR": "1"},
            )
            self.assertEqual(res_flag.returncode, 0)
            self.assertNotIn("\x1b[", res_flag.stdout)
            self.assertEqual(res_flag.stdout.strip(), "ERROR boom")

            res_env = self._run(
                [log_path, "ERROR", "--from-start", "--once", "--color"],
                env_overrides={"NO_COLOR": "1"},
            )
            self.assertEqual(res_env.returncode, 0)
            self.assertNotIn("\x1b[", res_env.stdout)
            self.assertEqual(res_env.stdout.strip(), "ERROR boom")

    def test_stdin_piping(self):
        res = self._run(
            ["-", "--pattern", "FATAL", "--json"],
            stdin_text="INFO ok\nFATAL out of memory\n",
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        records = [json.loads(line) for line in res.stdout.strip().splitlines()]
        self.assertEqual(len(records), 1)
        self.assertEqual(records[0]["file"], "-")
        self.assertEqual(records[0]["line"], "FATAL out of memory")

    def test_matches_trigger_exec_and_survive_rotation(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_path = os.path.join(tmp, "app.log")
            hits_path = os.path.join(tmp, "hits.txt")
            open(log_path, "w", encoding="utf-8").close()

            proc = subprocess.Popen(
                [
                    sys.executable,
                    SCRIPT,
                    log_path,
                    r"ERROR",
                    "--exec",
                    f"echo '{{line}}' >> {hits_path}",
                    "--poll-interval",
                    "0.05",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                time.sleep(0.25)

                with open(log_path, "a", encoding="utf-8") as f:
                    f.write("INFO starting up\n")
                    f.write("ERROR disk full\n")
                time.sleep(0.35)

                # Simulate logrotate: rename old file away, create a new inode at same path.
                os.rename(log_path, log_path + ".1")
                with open(log_path, "w", encoding="utf-8") as f:
                    f.write("ERROR after rotation\n")
                time.sleep(0.35)

                self.assertTrue(os.path.exists(hits_path), "expected --exec hook to fire")
                with open(hits_path, encoding="utf-8") as f:
                    hits = f.read()
                self.assertIn("disk full", hits)
                self.assertIn("after rotation", hits)
            finally:
                proc.terminate()
                proc.wait(timeout=5)
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()

    def test_in_place_truncation_handling(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_path = os.path.join(tmp, "app.log")
            hits_path = os.path.join(tmp, "hits.txt")
            with open(log_path, "w", encoding="utf-8") as f:
                f.write("INFO initial padding " + ("x" * 120) + "\n")

            proc = subprocess.Popen(
                [
                    sys.executable,
                    SCRIPT,
                    log_path,
                    "ERROR",
                    "--exec",
                    f"echo '{{line}}' >> {hits_path}",
                    "--poll-interval",
                    "0.05",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                time.sleep(0.25)

                with open(log_path, "a", encoding="utf-8") as f:
                    f.write("ERROR before truncate " + ("y" * 80) + "\n")
                time.sleep(0.35)

                # Truncate in place (copytruncate style) keeping same inode, smaller size.
                with open(log_path, "w", encoding="utf-8") as f:
                    f.write("ERROR after truncate\n")
                time.sleep(0.35)

                self.assertTrue(os.path.exists(hits_path))
                with open(hits_path, encoding="utf-8") as f:
                    hits = f.read()
                self.assertIn("before truncate", hits)
                self.assertIn("after truncate", hits)
            finally:
                proc.terminate()
                proc.wait(timeout=5)
                if proc.stdout:
                    proc.stdout.close()
                if proc.stderr:
                    proc.stderr.close()

    def test_cooldown_rate_limiting_with_exec_hook(self):
        with tempfile.TemporaryDirectory() as tmp:
            log_path = os.path.join(tmp, "app.log")
            hits_path = os.path.join(tmp, "hits.txt")
            with open(log_path, "w", encoding="utf-8") as f:
                f.write("ERROR burst-1\n")
                f.write("ERROR burst-2\n")
                f.write("ERROR burst-3\n")

            res = self._run(
                [
                    log_path,
                    "ERROR",
                    "--from-start",
                    "--once",
                    "--cooldown",
                    "30",
                    "--exec",
                    f"echo '{{line}}' >> {hits_path}",
                ]
            )
            self.assertEqual(res.returncode, 0, res.stderr)
            with open(hits_path, encoding="utf-8") as f:
                exec_lines = f.read().strip().splitlines()
            self.assertEqual(exec_lines, ["ERROR burst-1"])

    def test_webhook_delivery_and_desktop_notify_fallback(self):
        _WebhookRecorder.received = []
        server = HTTPServer(("127.0.0.1", 0), _WebhookRecorder)
        port = server.server_address[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()

        try:
            with tempfile.TemporaryDirectory() as tmp:
                log_path = os.path.join(tmp, "service.log")
                with open(log_path, "w", encoding="utf-8") as f:
                    f.write("ERROR upstream 502\n")

                # Successful webhook POST
                res = self._run(
                    [
                        log_path,
                        "ERROR",
                        "--from-start",
                        "--once",
                        "--webhook",
                        f"http://127.0.0.1:{port}/hook",
                    ]
                )
                self.assertEqual(res.returncode, 0, res.stderr)
                self.assertEqual(len(_WebhookRecorder.received), 1)
                req_data = _WebhookRecorder.received[0]
                self.assertEqual(req_data["content_type"], "application/json")
                self.assertEqual(req_data["payload"]["source"], "logwatch")
                self.assertEqual(req_data["payload"]["line"], "ERROR upstream 502")
                self.assertEqual(req_data["payload"]["pattern"], "ERROR")
        finally:
            server.shutdown()
            server.server_close()

        # Closed port -> webhook fails cleanly and falls back to desktop_notify (stderr when no notify-send)
        with tempfile.TemporaryDirectory() as tmp:
            log_path = os.path.join(tmp, "service.log")
            with open(log_path, "w", encoding="utf-8") as f:
                f.write("ERROR connection refused\n")

            res_fail = self._run(
                [
                    log_path,
                    "ERROR",
                    "--from-start",
                    "--once",
                    "--webhook",
                    f"http://127.0.0.1:{port}/hook",
                ],
                env_overrides={"PATH": ""},
            )
            self.assertEqual(res_fail.returncode, 0)
            self.assertIn("warning: webhook failed", res_fail.stderr)
            self.assertIn("[notify] logwatch: service.log (webhook fallback): ERROR connection refused", res_fail.stderr)

            # Direct --notify fallback when notify-send/osascript absent
            res_notify = self._run(
                [log_path, "ERROR", "--from-start", "--once", "--notify"],
                env_overrides={"PATH": ""},
            )
            self.assertEqual(res_notify.returncode, 0)
            self.assertIn("[notify] logwatch: service.log: ERROR connection refused", res_notify.stderr)


if __name__ == "__main__":
    unittest.main()
