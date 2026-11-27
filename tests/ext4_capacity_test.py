"""Nonprivileged checks for experiment evidence collection and bounded commands."""

import hashlib
import pathlib
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

import ext4_capacity
import ext4_offline_integration


class FileReadObservationTests(unittest.TestCase):
    def observe_zero(self, data, sectors):
        samples = [dict(offset=0)]
        with mock.patch.object(ext4_offline_integration.os, "open", return_value=9), \
                mock.patch.object(ext4_offline_integration.os, "close"), \
                mock.patch.object(ext4_offline_integration.observation, "direct_read",
                                  return_value=(data, 0.001)), \
                mock.patch.object(ext4_offline_integration.observation, "block_stats",
                                  side_effect=[(0, 0, 0, 0), (1, sectors, 0, 0)]):
            ext4_offline_integration.file_reads("unused-file", "unused-device", samples, True)
        return samples[0]

    def test_zero_read_with_metadata_activity_is_inconclusive_not_failure(self):
        sample = self.observe_zero(bytes(4096), 8)
        self.assertFalse(sample["aggregate_counter_proves_no_reads"])
        self.assertEqual(sample["device_read_sectors"], 8)

    def test_quiet_zero_read_proves_no_device_reads(self):
        self.assertTrue(self.observe_zero(bytes(4096), 0)["aggregate_counter_proves_no_reads"])

    def test_nonzero_unwritten_read_is_always_rejected(self):
        with self.assertRaisesRegex(RuntimeError, "unwritten file read was nonzero"):
            self.observe_zero(b"x" * 4096, 0)

    def test_initialized_read_does_not_retain_unwritten_counter_flag(self):
        data = b"x" * 4096
        samples = [dict(offset=0, raw_sha256=hashlib.sha256(data).hexdigest(),
                        aggregate_counter_proves_no_reads=True)]
        with mock.patch.object(ext4_offline_integration.os, "open", return_value=9), \
                mock.patch.object(ext4_offline_integration.os, "close"), \
                mock.patch.object(ext4_offline_integration.observation, "direct_read",
                                  return_value=(data, 0.001)), \
                mock.patch.object(ext4_offline_integration.observation, "block_stats",
                                  side_effect=[(0, 0, 0, 0), (1, 8, 0, 0)]):
            ext4_offline_integration.file_reads("unused-file", "unused-device", samples, False)
        self.assertNotIn("aggregate_counter_proves_no_reads", samples[0])

@unittest.skipUnless(pathlib.Path("/usr/bin/time").exists() and shutil.which("timeout"),
                     "GNU time and timeout are needed for timing-harness checks")
class TimingTests(unittest.TestCase):
    def test_capped_output_and_failure_metrics(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            command = [sys.executable, "-c",
                       "import sys; print('FIRST'); print('x'*200000); print('LAST'); sys.exit(7)"]
            result = ext4_capacity.timed_run(command, root, "failure", 5)
            output = (root / "failure.output.txt").read_text()
            self.assertEqual(result["exit_status"], 7)
            self.assertEqual(result["time_exit_status"], 7)
            self.assertIn("FIRST", output)
            self.assertIn("LAST", output)
            self.assertIn("output capped", output)
            self.assertLess(len(output), ext4_capacity.OUTPUT_LIMIT + 100)
            self.assertGreater(result["max_rss_kib"], 0)

    def test_timeout_keeps_gnu_time_evidence(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            result = ext4_capacity.timed_run(
                [sys.executable, "-c", "import time; time.sleep(20)"], root, "timeout", 0.2)
            self.assertEqual(result["status"], "timeout")
            self.assertEqual(result["exit_status"], 124)
            self.assertIn("user_seconds", result)
            self.assertIn("system_seconds", result)
            self.assertGreaterEqual(result["wall_seconds"], 0.2)

    def test_sanitizes_commands_and_both_raw_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            result = ext4_capacity.timed_run(
                [sys.executable, "-c", "print('PRIVATE_MARKER')"], root, "sanitized", 5,
                lambda text: text.replace("PRIVATE_MARKER", "<redacted>"))
            self.assertNotIn("PRIVATE_MARKER", str(result))
            for path in root.iterdir():
                self.assertNotIn("PRIVATE_MARKER", path.read_text())

    def test_interruption_stops_the_timed_command(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            pid_file = root / "command.pid"
            command = [
                sys.executable, "-c",
                "import os,pathlib,time; pathlib.Path(" + repr(str(pid_file)) +
                ").write_text(str(os.getpid())); time.sleep(30)",
            ]
            runner = [
                sys.executable, "-c",
                "import pathlib,signal; import ext4_capacity as h; "
                "signal.signal(signal.SIGTERM, signal.default_int_handler); "
                f"h.timed_run({command!r}, pathlib.Path({str(root)!r}), 'interrupt', 60)",
            ]
            process = subprocess.Popen(runner, cwd=pathlib.Path(__file__).parent,
                                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            try:
                deadline = time.monotonic() + 5
                while not pid_file.exists() and time.monotonic() < deadline:
                    time.sleep(0.02)
                self.assertTrue(pid_file.exists(), "timed command did not start")
                pid = int(pid_file.read_text())
                process.send_signal(signal.SIGTERM)
                process.communicate(timeout=10)
                self.assertNotEqual(process.returncode, 0)
                self.assertFalse(pathlib.Path(f"/proc/{pid}").exists(),
                                 "interrupted timed command remained alive")
            finally:
                if process.poll() is None:
                    process.send_signal(signal.SIGTERM)
                    try:
                        process.communicate(timeout=10)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.communicate()


if __name__ == "__main__":
    unittest.main()
