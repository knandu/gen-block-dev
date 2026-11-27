"""Unprivileged allocation-tool checks; no ublk device is involved."""

import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest

TOOL = pathlib.Path(__file__).resolve().parents[1] / "tools/materialize-file.py"


@unittest.skipUnless(shutil.which("fallocate"), "Linux fallocate utility is required")
class MaterializeTests(unittest.TestCase):
    def run_tool(self, path, size, *options):
        result = subprocess.run([sys.executable, str(TOOL), str(path), size, *options],
                                capture_output=True, text=True)
        return result, json.loads(result.stdout) if result.stdout else None

    def test_preallocates_zero_read_file_and_separates_timings(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "allocated"
            result, record = self.run_tool(path, "1MiB", "--sync")
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
            self.assertEqual(path.read_bytes(), bytes(1024 ** 2))
            self.assertEqual(record["logical_bytes"], 1024 ** 2)
            self.assertGreaterEqual(record["filesystem_allocated_bytes"], 1024 ** 2)
            for stage in ("create_truncate", "preallocate", "sync"):
                self.assertGreaterEqual(record["timings_seconds"][stage], 0)

    def test_existing_file_and_symlink_are_not_modified(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "existing"
            path.write_bytes(b"preserve")
            result, _ = self.run_tool(path, "1M")
            self.assertNotEqual(result.returncode, 0)
            link = pathlib.Path(directory) / "link"
            link.symlink_to(path)
            result, _ = self.run_tool(link, "1M", "--replace")
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(path.read_bytes(), b"preserve")

    def test_explicit_replace_resets_old_initialized_contents(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "existing"
            path.write_bytes(b"not zero" * 512)
            result, record = self.run_tool(path, "8KiB", "--replace")
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertEqual(record["logical_bytes"], 8192)
            self.assertEqual(path.read_bytes(), bytes(8192))
            link = pathlib.Path(directory) / "hardlink"
            os.link(path, link)
            result, _ = self.run_tool(path, "1M", "--replace")
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(path.stat().st_size, 8192)

    def test_invalid_size_creates_no_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = pathlib.Path(directory) / "absent"
            for size in ("0", "1.5T", "-1", "8EiB"):
                result, _ = self.run_tool(path, size)
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse(path.exists())

    def test_failed_allocator_reports_stage_and_preserves_sparse_file(self):
        with tempfile.TemporaryDirectory() as directory:
            root = pathlib.Path(directory)
            allocator = root / "fallocate"
            allocator.write_text("#!/bin/sh\necho 'injected allocation failure' >&2\nexit 7\n")
            allocator.chmod(0o755)
            path = root / "partial"
            environment = dict(os.environ, PATH=str(root) + ":" + os.environ["PATH"])
            result = subprocess.run([sys.executable, str(TOOL), str(path), "1MiB", "--sync"],
                                    env=environment, capture_output=True, text=True)
            self.assertEqual(result.returncode, 1)
            record = json.loads(result.stdout)
            self.assertEqual(record["failed_stage"], "preallocate")
            self.assertEqual(record["allocation_exit_status"], 7)
            self.assertIn("injected allocation failure", record["error"])
            self.assertEqual(path.stat().st_size, 1024 ** 2)
            self.assertEqual(path.stat().st_blocks, 0)
            self.assertNotIn("sync", record["timings_seconds"])


if __name__ == "__main__":
    unittest.main()
