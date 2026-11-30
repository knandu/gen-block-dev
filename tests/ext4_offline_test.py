"""Unprivileged libext2fs tests on disposable images, never mounted."""

import hashlib
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest

BINARY = pathlib.Path(sys.argv.pop(1)).resolve()
ENGINE = pathlib.Path(sys.argv.pop(1)).resolve()
BLOCK = 4096
ACK = "--confirm-offline-metadata-change"


def command(*args, expected=0):
    result = subprocess.run(list(map(str, args)), capture_output=True, text=True)
    if result.returncode != expected:
        raise AssertionError(result.stdout + result.stderr)
    return result


class OfflineTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="genblock-ext4-image-")
        self.addCleanup(self.temporary.cleanup)
        self.root = pathlib.Path(self.temporary.name)
        self.image = self.root / "fs.img"
        self.serial = 0
        self.fixture()

    def debug(self, lines):
        script = self.root / "debugfs.commands"
        script.write_text("\n".join(lines) + "\n")
        return command("debugfs", "-w", "-f", script, self.image)

    def fixture(self, kind="deep", cluster=None, ext4=True):
        with open(self.image, "wb") as image:
            image.truncate(64 * 1024 ** 2)
        options = ["-q", "-F", "-b", "4096", "-i", "4194304"]
        if cluster:
            options += ["-O", "bigalloc", "-C", str(cluster)]
        command("mkfs.ext4" if ext4 else "mkfs.ext2", *options, self.image)
        payload = self.root / "payload"
        payload.write_bytes(bytes(range(256)) * 16)
        if kind in ("initialized", "mixed"):
            lines = [f"write {payload} /target"]
            if kind == "mixed":
                lines += ["fallocate /target 1 255", "set_inode_field /target size 1048576"]
        else:
            lines = ["write /dev/null /target"]
            if kind == "sparse":
                lines += ["set_inode_field /target size 1048576"]
            elif kind == "hole":
                lines += ["fallocate /target 0 255", "fallocate /target 512 767",
                          "set_inode_field /target size 3145728"]
            elif kind == "single":
                lines += ["fallocate /target 0 255", "set_inode_field /target size 1048576"]
            else:
                # Alternating files force >4 on-disk extents and an external
                # checksum-bearing extent block, without privileged mounting.
                lines += ["write /dev/null /filler"]
                for index in range(6):
                    lines += [f"fallocate /target {index * 256} {(index + 1) * 256 - 1}",
                              f"fallocate /filler {index * 256} {(index + 1) * 256 - 1}"]
                lines += ["set_inode_field /target size 6291456",
                          "set_inode_field /filler size 6291456"]
        self.debug(lines)

    def digest(self):
        digest = hashlib.sha256()
        with open(self.image, "rb") as image:
            for chunk in iter(lambda: image.read(1024 ** 2), b""):
                digest.update(chunk)
        return digest.hexdigest()

    def tool(self, action="inspect", *extra, path="/target", environment=None):
        self.serial += 1
        output = self.root / f"report-{self.serial}.json"
        args = [BINARY, action, "--image", self.image, "--json-output", output]
        if path is not None:
            args += ["--path", path]
        args += list(extra)
        result = subprocess.run(list(map(str, args)), capture_output=True, text=True, env=environment)
        report = json.loads(output.read_text()) if output.exists() else None
        return result, report, output

    def rejected(self, *args, path="/target", environment=None):
        before = self.digest()
        result, report, _ = self.tool("materialize", ACK, *args, path=path, environment=environment)
        self.assertNotEqual(result.returncode, 0, result.stdout)
        self.assertEqual(self.digest(), before, result.stderr)
        return report

    def convert(self):
        result, before, _ = self.tool()
        self.assertEqual(result.returncode, 0, result.stderr)
        result, manifest, output = self.tool("materialize", ACK)
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        after = json.loads(pathlib.Path(str(output) + ".result.json").read_text())
        return before, manifest, after

    def test_help(self):
        self.assertIn("offline", command(BINARY, "--help").stdout.lower())

    def test_argument_parsing(self):
        for args in ([], ["unknown"], ["inspect"], ["inspect", "--bad", "value"]):
            result = subprocess.run([str(BINARY), *args], capture_output=True)
            self.assertNotEqual(result.returncode, 0)

    def test_device_mode_refuses_direct_regular_file_access(self):
        before = self.digest()
        result = subprocess.run([str(BINARY), "materialize", "--device", str(self.image),
                                 "--path", "/target", "--genblock-config",
                                 str(self.root / "disk.conf"), ACK], capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("requires a block device", result.stderr)
        self.assertEqual(before, self.digest())

    def test_image_hardlink_rejection(self):
        os.link(self.image, self.root / "alias.img")
        self.rejected()

    def test_missing_acknowledgement(self):
        before = self.digest()
        result, _, _ = self.tool("materialize")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn(ACK, result.stderr)
        self.assertEqual(self.digest(), before)

    def test_mounted_rejection(self):
        self.rejected(environment=dict(os.environ, EXT2FS_PRETEND_RW_MOUNT="1"))

    def test_readonly_mounted_rejection(self):
        self.rejected(environment=dict(os.environ, EXT2FS_PRETEND_RO_MOUNT="1"))

    def test_dirty_rejection(self):
        self.debug(["set_super_value state 0"])
        report = self.rejected()
        self.assertIn("filesystem is not clean", report["reasons"])

    def test_journal_replay_rejection(self):
        self.debug(["feature needs_recovery"])
        report = self.rejected()
        self.assertTrue(report["journal_replay_required"])

    def test_non_ext4_rejection(self):
        self.fixture(ext4=False)
        report = self.rejected()
        self.assertIn("requires ext4 extents and an internal journal", report["reasons"])

    def test_missing_path(self):
        self.rejected(path="/absent")

    def test_directory_rejection(self):
        report = self.rejected(path="/")
        self.assertEqual(report["file_type"], "directory")

    def test_symlink_rejection(self):
        self.debug(["symlink /link /target"])
        report = self.rejected(path="/link")
        self.assertEqual(report["file_type"], "symlink")

    def test_parent_symlink_rejection(self):
        self.debug(["symlink /parent /"])
        self.rejected(path="/parent/target")

    def test_non_extent_inode(self):
        # An empty legacy inode is valid; it has neither stale extent bytes nor
        # leaked allocations. Its size then describes ordinary sparse holes.
        self.debug(["write /dev/null /legacy", "set_inode_field /legacy flags 0",
                    "set_inode_field /legacy block[0] 0",
                    "set_inode_field /legacy block[1] 0",
                    "set_inode_field /legacy size 4096"])
        report = self.rejected(path="/legacy")
        self.assertIn("target does not use extents", report["reasons"])

    def test_sparse_rejection(self):
        self.fixture("sparse")
        report = self.rejected()
        self.assertGreater(report["hole_count"], 0)

    def test_internal_hole_rejection(self):
        self.fixture("hole")
        report = self.rejected()
        self.assertGreater(report["hole_count"], 0)

    def test_mixed_extents_rejection(self):
        self.fixture("mixed")
        report = self.rejected()
        self.assertGreater(report["unwritten_extent_count"], 0)
        self.assertGreater(report["initialized_extent_count"], 0)

    def test_initialized_rejection(self):
        self.fixture("initialized")
        report = self.rejected()
        self.assertEqual(report["unwritten_extent_count"], 0)

    def test_unsupported_filesystem_feature(self):
        self.debug(["feature ea_inode"])
        report = self.rejected()
        self.assertIn("unsupported incompatible filesystem features", report["reasons"])

    def test_shared_blocks_feature(self):
        self.debug(["feature shared_blocks"])
        report = self.rejected()
        self.assertIn("unsupported read-only-compatible filesystem features", report["reasons"])

    def test_unsupported_inode_flags(self):
        for flag in (0x800, 0x100000, 0x10000000, 0x4):
            with self.subTest(flag=flag):
                self.debug([f"set_inode_field /target flags {0x80000 | flag}"])
                report = self.rejected()
                self.assertTrue(any("unsupported inode flags" in reason for reason in report["reasons"]))

    def test_inventory_and_json(self):
        result, report, _ = self.tool()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(report["eligible"], report["reasons"])
        self.assertGreater(report["extent_count"], 4)
        self.assertGreater(report["extent_tree_depth"], 0)
        self.assertEqual(report["extent_count"], len(report["extents"]))
        self.assertEqual(report["unwritten_extent_count"], report["extent_count"])
        self.assertEqual(sum(e["length"] for e in report["extents"]) * BLOCK, report["file_size"])

    def test_inspect_no_writes(self):
        before = self.digest()
        result, _, _ = self.tool()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.digest(), before)

    def test_dryrun_no_writes_and_exact_plan(self):
        before = self.digest()
        result, report, _ = self.tool("materialize", "--dry-run")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(self.digest(), before)
        self.assertTrue(all(e["unwritten"] for e in report["extents"]))
        self.assertTrue(all(not e["unwritten"] for e in report["proposed_extents"]))
        self.assertEqual(report["data_block_writes"], 0)
        self.assertFalse(report["physical_mappings_changed"])
        self.assertTrue(report["expected_metadata_byte_ranges"])

    def test_failed_validation_no_writes(self):
        self.rejected("--inode", "2")

    def test_global_integrity_preflight_rejects_bad_block_count(self):
        self.debug(["set_inode_field /target blocks 1"])
        report = self.rejected()
        self.assertIn("mandatory read-only e2fsck preflight failed", report["reasons"])

    def test_unsupported_block_geometry(self):
        command("mkfs.ext4", "-q", "-F", "-b", "1024", self.image)
        self.debug(["write /dev/null /target", "fallocate /target 0 1023",
                    "set_inode_field /target size 1048576"])
        report = self.rejected()
        self.assertEqual(report["filesystem_block_size"], 1024)
        self.assertTrue(any("4096-byte" in reason for reason in report["reasons"]))

    def test_manifest(self):
        before, manifest, after = self.convert()
        self.assertEqual(manifest["status"], "planned")
        self.assertEqual(manifest["extents"], before["extents"])
        self.assertEqual(manifest["proposed_extents"], after["extents"])
        for key in ("filesystem_uuid", "inode", "inode_generation", "file_size", "cluster_size"):
            self.assertEqual(manifest[key], after[key])
        self.assertTrue(manifest["tool_version"])
        self.assertTrue(manifest["command_line"])
        self.assertGreater(manifest["timestamp_unix_seconds"], 0)

    def test_mapping_size_and_allocation_preservation(self):
        before, _, after = self.convert()
        for key in ("file_size", "allocated_blocks_512", "extent_count", "extent_tree_depth"):
            self.assertEqual(before[key], after[key])
        for old, new in zip(before["extents"], after["extents"]):
            for key in ("logical", "physical", "length"):
                self.assertEqual(old[key], new[key])
            self.assertFalse(new["unwritten"])

    def test_metadata_checksums(self):
        self.convert()
        command("e2fsck", "-fn", self.image)

    def test_neighboring_inodes_are_unchanged(self):
        self.fixture("single")
        data = self.image.read_bytes()
        _, manifest, after = self.convert()
        updated = self.image.read_bytes()
        window = manifest["inode_metadata_byte_range"]
        start, end = window["offset"], window["offset"] + window["length"]
        page = start // BLOCK * BLOCK
        self.assertEqual(data[page:start], updated[page:start])
        self.assertEqual(data[end:page + BLOCK], updated[end:page + BLOCK])
        self.assertEqual(after["extent_tree_depth"], 0)

    def test_only_inventoried_metadata_changes_no_data_writes(self):
        _, inventory, _ = self.tool()
        # Nonzero underlying bytes are legal beneath an unwritten extent.
        # Fixture writes affect data only; the tool must preserve every byte.
        with open(self.image, "r+b", buffering=0) as image:
            for extent in inventory["extents"]:
                image.seek(extent["physical"] * BLOCK)
                image.write(bytes(range(256)) * 16)
        before = self.image.read_bytes()
        _, _, after = self.convert()
        data = self.image.read_bytes()
        allowed = {r["offset"] // BLOCK for r in inventory["expected_metadata_byte_ranges"]}
        changed = {index // BLOCK for index in range(0, len(data), BLOCK)
                   if before[index:index + BLOCK] != data[index:index + BLOCK]}
        self.assertTrue(changed)
        self.assertTrue(changed <= allowed, changed - allowed)
        for extent in inventory["extents"]:
            start, length = extent["physical"] * BLOCK, extent["length"] * BLOCK
            self.assertEqual(before[start:start + length], data[start:start + length])
        self.assertEqual(after["data_block_writes"], 0)
        self.assertGreater(after["metadata_io_requested_bytes"], 0)

    def test_bigalloc_image(self):
        self.fixture(cluster=1048576)
        before, _, after = self.convert()
        self.assertTrue(before["bigalloc"])
        self.assertEqual(after["cluster_size"], 1048576)
        command("e2fsck", "-fn", self.image)

    def test_inode_only_selection(self):
        _, report, _ = self.tool()
        result, _, _ = self.tool("materialize", ACK, "--inode", str(report["inode"]), path=None)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_other_inode_type(self):
        self.debug(["mknod fifo p"])
        report = self.rejected(path="/fifo")
        self.assertEqual(report["file_type"], "other")

    def recipe_fixture(self, state=0, device_block=4096):
        config = self.root / "disk.conf"
        command(ENGINE, "create", config, self.image.stat().st_size,
                "--block-size", device_block, "--seed", 42)
        _, report, _ = self.tool()
        ratio = BLOCK // device_block
        extent = report["extents"][0]
        # Check the final device sub-block, not only the first 4K-block recipe.
        lba = extent["physical"] * ratio + ratio - 1
        with open(str(config) + ".map", "r+b", buffering=0) as mapping:
            mapping.seek(lba)
            mapping.write(bytes([state]))
        return config, lba, sum(e["length"] for e in report["extents"]) * ratio

    def test_generated_recipe_precheck_and_smaller_device_blocks(self):
        config, _, count = self.recipe_fixture(device_block=512)
        result, report, _ = self.tool("materialize", ACK, "--genblock-config", str(config))
        self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        self.assertEqual(report["recipe_precheck"]["blocks_by_recipe"], {"0": count})
        self.assertEqual(report["recipe_precheck"]["device_block_size"], 512)
        command("e2fsck", "-fn", self.image)

    def test_recipe_refusals_do_not_mutate_filesystem_or_map(self):
        config, lba, _ = self.recipe_fixture(device_block=512)
        mapping = pathlib.Path(str(config) + ".map")
        for state in (1, 2, 3, 8, 255):
            with self.subTest(state=state):
                with open(mapping, "r+b", buffering=0) as output:
                    output.seek(lba)
                    output.write(bytes([state]))
                before = mapping.read_bytes()
                report = self.rejected("--genblock-config", str(config))
                self.assertIn(f"disallowed target recipe {state}: 1 device blocks", report["reasons"])
                self.assertEqual(report["recipe_precheck"]["blocks_by_recipe"][str(state)], 1)
                self.assertEqual(mapping.read_bytes(), before)

    def test_explicit_recipe_overrides_are_reported(self):
        for state, flag, field in (
                (1, "--allow-written-i-know-this-may-expose-old-data", "allow_written_old_data"),
                (2, "--allow-zero-i-know-this-is-not-generated", "allow_zero_not_generated"),
                (8, "--allow-dictionary", "allow_dictionary")):
            with self.subTest(state=state):
                self.fixture()
                for path in self.root.glob("disk.conf*"):
                    path.unlink()
                config, _, _ = self.recipe_fixture(state)
                if state == 8:
                    corpus = self.root / "dictionary"
                    corpus.write_bytes(b"D" * BLOCK)
                    command(ENGINE, "dictionary-add", config, corpus)
                result, report, output = self.tool("materialize", ACK, "--genblock-config", str(config), flag)
                self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
                self.assertIn("WARNING", result.stderr)
                self.assertTrue(report["recipe_precheck"][field])
                completion = json.loads(pathlib.Path(str(output) + ".result.json").read_text())
                self.assertTrue(completion["recipe_precheck"][field])
                self.assertEqual(completion["recipe_precheck"]["blocks_by_recipe"][str(state)], 1)

    def test_truncated_recipe_map_is_an_error_not_generated(self):
        config, _, _ = self.recipe_fixture()
        pathlib.Path(str(config) + ".map").write_bytes(b"")
        report = self.rejected("--genblock-config", str(config))
        self.assertIn("backing or map size does not match config", report["reasons"])


if __name__ == "__main__":
    for node in pathlib.Path("/sys/block").iterdir():
        if node.name.startswith("loop") and (node / "loop").exists() and \
                not os.access("/dev/" + node.name, os.R_OK):
            print("SKIP: active loop bindings cannot be inspected with available permissions")
            sys.exit(77)
    if any(shutil.which(tool) is None for tool in ("mkfs.ext4", "mkfs.ext2", "debugfs", "e2fsck")):
        print("SKIP: e2fsprogs image-fixture utilities are required")
        sys.exit(77)
    unittest.main()
