"""Explicitly privileged, owned-device tests of offline ext4 materialization.

The materializer validates the definition and recipes itself. Independent map
scans here additionally verify that conversion preserves target recipes.
"""

import argparse
import bisect
import hashlib
import json
import os
import pathlib
import random
import shutil
import signal
import subprocess
import sys
import tempfile
import time

import ext4_capacity as capacity
import ext4_materialization as observation

B = 4096


def fiemap(path):
    size = path.stat().st_size
    result = []
    with open(path, "rb") as source:
        start = 0
        while start < size:
            batch = observation.mappings(source.fileno(), start, size - start)
            if not batch:
                raise RuntimeError("FIEMAP contains holes")
            for extent in batch:
                if extent["logical"] != start:
                    raise RuntimeError("FIEMAP is not contiguous")
                if extent["flags"] & (0x2 | 0x4 | 0x8 | 0x80 | 0x100 | 0x200 | 0x400 | 0x2000):
                    raise RuntimeError("ambiguous/unsupported FIEMAP mapping")
                result.append(extent)
                start = extent["logical"] + extent["length"]
            if start <= batch[0]["logical"]:
                raise RuntimeError("FIEMAP did not advance")
    return result


def mapped_samples(extents, positions):
    starts = [e["logical"] for e in extents]
    samples = []
    for offset in sorted(positions):
        index = bisect.bisect_right(starts, offset) - 1
        extent = extents[index]
        if not extent["logical"] <= offset < extent["logical"] + extent["length"]:
            raise RuntimeError("sample is not covered by FIEMAP")
        physical = extent["physical"] + offset - extent["logical"]
        if physical % B:
            raise RuntimeError("sample is not device-block aligned")
        samples.append(dict(offset=offset, physical=physical, physical_lba=physical // B,
                            unwritten=bool(extent["flags"] & observation.UNWRITTEN)))
    return samples


def positions(size, extents, random_count, device_size):
    result = {0, size // 2 // B * B, size - B}
    randomizer = random.Random(42)
    result.update(randomizer.randrange(size // B) * B for _ in range(random_count))
    if len(extents) <= 4096:
        for e in extents:
            result.add(e["logical"])
            result.add(min(size, e["logical"] + e["length"]) - B)
    for e in extents:
        if e["physical"] <= device_size - B < e["physical"] + e["length"]:
            result.add(e["logical"] + device_size - B - e["physical"])
    return result


def file_reads(path, device, samples, zero, allow_zero=False):
    fd = os.open(path, os.O_RDONLY | os.O_DIRECT)
    try:
        for sample in samples:
            data, first = observation.direct_read(fd, sample["offset"])
            before = observation.block_stats(device)
            repeated, elapsed = observation.direct_read(fd, sample["offset"])
            after = observation.block_stats(device)
            if data != repeated:
                raise RuntimeError("sample changed between direct reads")
            digest = hashlib.sha256(data).hexdigest()
            if zero:
                if data != bytes(B):
                    raise RuntimeError(f"unwritten file read was nonzero at offset {sample['offset']}: sha256={digest}")
                # Disk counters include extent-tree/journal reads, including
                # asynchronous metadata I/O. Only a zero delta proves no reads;
                # a positive delta cannot identify target data-block I/O.
                sample["aggregate_counter_proves_no_reads"] = after[1] == before[1]
            else:
                sample.pop("aggregate_counter_proves_no_reads", None)
                if digest != sample["raw_sha256"] or (not allow_zero and data == bytes(B)):
                    raise RuntimeError("initialized file does not match recorded raw GENERATED data")
            sample.update(file_sha256=digest, read_seconds=elapsed, first_read_seconds=first,
                          device_read_sectors=after[1] - before[1])
    finally:
        os.close(fd)


def raw_samples(device, recipe, samples, mount, allowed_recipe=0):
    if mount.is_mount():
        raise RuntimeError("raw data observations require clean unmount")
    fd = os.open(device, os.O_RDONLY | os.O_DIRECT)
    try:
        with open(recipe, "rb") as mapping:
            for sample in samples:
                state = os.pread(mapping.fileno(), 1, sample["physical_lba"])
                if len(state) != 1 or state[0] not in (0, allowed_recipe):
                    raw, _ = observation.direct_read(fd, sample["physical"])
                    raise RuntimeError(
                        f"target data recipe {state.hex()} is not GENERATED: "
                        f"file_offset={sample['offset']} physical_lba={sample['physical_lba']} "
                        f"raw_is_zero={raw == bytes(B)} raw_sha256={hashlib.sha256(raw).hexdigest()}")
                raw, elapsed = observation.direct_read(fd, sample["physical"])
                expected = observation.generated(42, sample["physical_lba"]) if state[0] == 0 else \
                    (bytes(B) if state[0] == 2 else observation.PAYLOAD)
                if raw != expected:
                    raise RuntimeError("raw device bytes differ from the independent recipe expectation")
                sample.update(recipe_state=state[0], raw_sha256=hashlib.sha256(raw).hexdigest(),
                              raw_read_seconds=elapsed)
    finally:
        os.close(fd)


def all_generated(recipe, extents, allowed_recipe=0):
    digest = hashlib.sha256()
    total = 0
    counts = {}
    with open(recipe, "rb") as source:
        for extent in extents:
            first, remaining = extent["physical"], extent["length"]
            while remaining:
                count = min(remaining, 1024 ** 2)
                data = os.pread(source.fileno(), count, first)
                if len(data) != count or any(state not in (0, allowed_recipe) for state in set(data)):
                    raise RuntimeError("a target data block has an unexpected recipe")
                for state in set(data):
                    counts[str(state)] = counts.get(str(state), 0) + data.count(state)
                digest.update(data)
                total += count
                first += count
                remaining -= count
    return dict(recipe_bytes_checked=total, sha256=digest.hexdigest(),
                all_generated=set(counts) == {"0"}, blocks_by_recipe=counts)


def compression_profile(path):
    digest, all_zero, size = hashlib.sha256(), True, 0
    with open(path, "rb") as source:
        while chunk := source.read(1024 ** 2):
            size += len(chunk)
            digest.update(chunk)
            all_zero = all_zero and not any(chunk)
    result = dict(input_bytes=size, all_zero=all_zero, sha256=digest.hexdigest(), compressed_bytes={},
                  commands={}, versions={})
    for name, options in (("gzip", ["-n", "-c"]), ("zstd", ["-q", "-c"]), ("xz", ["-c"])):
        command = [name, *options]
        result["commands"][name] = command
        result["versions"][name] = subprocess.check_output([name, "--version"], text=True).splitlines()[0]
        with open(path, "rb") as source, tempfile.TemporaryFile() as errors:
            with subprocess.Popen(command, stdin=source, stdout=subprocess.PIPE, stderr=errors) as process:
                compressed = 0
                while chunk := process.stdout.read(1024 ** 2):
                    compressed += len(chunk)
                if process.wait():
                    errors.seek(0)
                    raise RuntimeError(f"{name} failed: {errors.read(4096).decode(errors='replace')}")
        result["compressed_bytes"][name] = compressed
    return result


def run(args):
    needed = ("mkfs.ext4", "e2fsck", "mount", "umount", "fallocate", "dumpe2fs",
              "blockdev", "timeout", "filefrag", "sync", "ldd")
    if args.negative_tests:
        needed += ("debugfs",)
    if args.demo:
        needed += ("gzip", "zstd", "xz")
    if not args.run:
        raise RuntimeError("explicit --run is required")
    if os.geteuid() != 0 or not pathlib.Path("/dev/ublk-control").exists() or \
            any(shutil.which(tool) is None for tool in needed) or not pathlib.Path("/usr/bin/time").exists():
        print("SKIP: root, ublk support, GNU time, and filesystem utilities are required")
        return 77
    binary, materializer = pathlib.Path(args.binary).resolve(), pathlib.Path(args.materializer).resolve()
    if not all(p.is_file() and os.access(p, os.X_OK) for p in (binary, materializer)):
        print("SKIP: both built executables are required")
        return 77
    for program, library in ((binary, "libublksrv"), (materializer, "libext2fs")):
        linked = subprocess.run(["ldd", program], capture_output=True, text=True)
        if linked.returncode or library not in linked.stdout or "not found" in linked.stdout:
            print(f"SKIP: dynamically linked {library} must be available")
            return 77
    storage = pathlib.Path(args.storage).resolve(strict=True)
    work = pathlib.Path(tempfile.mkdtemp(prefix="genblock-offline-", dir=storage))
    if work.stat().st_uid != 0 or work.is_symlink():
        raise RuntimeError("temporary resource ownership cannot be proven")
    results = pathlib.Path(args.results) if args.results else work.parent / (work.name + "-results")
    results.mkdir(exist_ok=False)
    config, data, recipe, mount = (work / name for name in ("disk.conf", "disk.data", "disk.map", "mount"))
    mount.mkdir()
    context = work / "context.json"
    capacity.save_context(context, dict(binary=str(binary), config=str(config), mount=str(mount),
                                       backend_log=str(work / "backend.log"), capacity_bytes=args.capacity_bytes))
    record = dict(capacity_bytes=args.capacity_bytes, device_block_size=B, seed=42,
                  geometry=args.geometry, cluster_bytes=args.cluster_bytes,
                  stages={}, cleanup_ok=False, samples=[], allocations={})
    device = None
    device_identity = None
    expected_recipe = {"written": 1, "zero-tail": 2}.get(args.recipe_case, 0)
    overrides = {1: ("--allow-written-i-know-this-may-expose-old-data",),
                 2: ("--allow-zero-i-know-this-is-not-generated",)}.get(expected_recipe, ())
    record["recipe_case"] = args.recipe_case

    def sanitize(text):
        for actual, replacement in ((str(work), "<case>"), (str(results.resolve()), "<results>"),
                                    (str(binary), "<genblock>"), (str(materializer), "<materializer>"),
                                    (str(pathlib.Path(__file__).resolve().parents[1]), "<repository>"),
                                    (str(storage), "<storage>"), (os.uname().nodename, "<redacted-host>")):
            text = text.replace(actual, replacement)
        return text

    def persist():
        (results / "result.json").write_text(sanitize(json.dumps(record, indent=2)) + "\n")

    def stage(label, command, required=True, timeout=300):
        outcome = capacity.timed_run(command, results, label, timeout, sanitize,
                                     48 * 1024 ** 3, (data, recipe), 24 * 1024 ** 3)
        record["stages"][label] = outcome
        persist()
        if required and outcome["status"] != "ok":
            raise RuntimeError(f"{label}: {outcome['status']}, exit {outcome['exit_status']}")
        return outcome

    def measure(label, function):
        if device is not None:
            owned_device()
        start = time.monotonic()
        try:
            value = function()
        except Exception:
            record["stages"][label] = dict(wall_seconds=time.monotonic() - start,
                                           exit_status=1, status="failed")
            persist()
            raise
        record["stages"][label] = dict(wall_seconds=time.monotonic() - start,
                                       exit_status=0, status="ok")
        persist()
        return value

    def allocation(label):
        values = {name: dict(apparent_bytes=path.stat().st_size,
                             physical_bytes=path.stat().st_blocks * 512)
                  for name, path in (("backing", data), ("map", recipe))}
        if args.host_container_file:
            path = pathlib.Path(args.host_container_file)
            values["container"] = dict(apparent_bytes=path.stat().st_size,
                                       physical_bytes=path.stat().st_blocks * 512)
        record["allocations"][label] = values
        with open(recipe, "rb") as source:
            tail = os.pread(source.fileno(), 16, args.capacity_bytes // B - 16)
        record.setdefault("device_tail_recipe_states", {})[label] = list(tail)
        persist()
        return values

    def identity():
        node = (pathlib.Path("/sys/block") / pathlib.Path(device).name).stat()
        return node.st_ino, node.st_ctime_ns, pathlib.Path(device).stat().st_rdev

    def owned_device():
        saved = capacity.load_context(context)
        if not capacity.own_backend(saved) or identity() != device_identity:
            raise RuntimeError("device/backend ownership changed; refusing device operations")

    def unmount(label):
        owned_device()
        if mount.stat().st_dev != pathlib.Path(device).stat().st_rdev:
            raise RuntimeError("mount does not belong to the owned device")
        stage(label, ["umount", mount])

    def tool(label, operation, *options):
        owned_device()
        if mount.is_mount():
            raise RuntimeError("offline tool stage requires an unmounted filesystem")
        output = results / (label + ".json")
        stats = pathlib.Path("/sys/block") / pathlib.Path(device).name / "stat"
        before_writes = int(stats.read_text().split()[6])
        before_files = [p.stat().st_blocks for p in (data, recipe)]
        stage(label, [materializer, operation, "--device", device, "--path", "/target",
                      "--genblock-config", config, "--json-output", output, *options])
        if operation == "inspect" or "--dry-run" in options:
            if int(stats.read_text().split()[6]) != before_writes or \
                    [p.stat().st_blocks for p in (data, recipe)] != before_files:
                raise RuntimeError("read-only tool stage mutated the device")
            record["stages"][label]["device_write_bytes"] = 0
            persist()
        return json.loads(output.read_text())

    def negative(label, path, extra=(), definition=None):
        owned_device()
        stats = pathlib.Path("/sys/block") / pathlib.Path(device).name / "stat"
        before_writes = int(stats.read_text().split()[6])
        before_files = [p.stat().st_blocks for p in (data, recipe)]
        output = results / (label + ".json")
        rejected = stage(label, [materializer, "materialize", "--device", device,
                                 "--path", path, "--genblock-config", definition or config,
                                 "--json-output", output, *extra], required=False)
        expected = 1 if label in ("reject_missing_ack", "reject_missing_path",
                                   "reject_path_inode_mismatch", "reject_unrelated_definition") else 2
        if rejected["exit_status"] != expected or int(stats.read_text().split()[6]) != before_writes or \
                [p.stat().st_blocks for p in (data, recipe)] != before_files:
            raise RuntimeError("rejected operation mutated the device")
        record["stages"][label]["device_write_bytes"] = 0
        persist()

    failed = False
    try:
        stage("create_device", [binary, "create", config, args.capacity_bytes,
                               "--block-size", B, "--seed", 42, "--data", data, "--map", recipe])
        allocation("created")
        stage("start", [sys.executable, capacity.__file__, "--_action", "expose", "--context", context], timeout=40)
        device = capacity.load_context(context)["device"]
        device_identity = identity()
        record["owned_device_identity"] = list(device_identity)
        features = "64bit,meta_bg,^resize_inode" + (",bigalloc" if args.geometry == "bigalloc" else "")
        mkfs = ["mkfs.ext4", "-F", "-b", B, "-i", 4194304, "-O", features,
                "-E", "lazy_itable_init=1,lazy_journal_init=1,nodiscard"]
        if args.recipe_case == "zero-tail":
            mkfs += ["-m", "0"]
        if args.geometry == "bigalloc":
            mkfs += ["-C", args.cluster_bytes]
        stage("mkfs_dry_run", [*mkfs, "-n", device])
        stage("mkfs", [*mkfs, "-q", device])
        allocation("mkfs")
        stage("geometry", ["dumpe2fs", "-h", device])
        stage("mount", ["mount", "-t", "ext4", "-o", "noinit_itable,noatime", device, mount])
        stage("df", ["df", "-B1", "-T", mount])
        if args.recipe_case == "zero-tail":
            # ext4 separately reserves clusters for metadata. Only this owned,
            # near-full negative fixture disables that per-filesystem reserve.
            owned_device()
            reserve = pathlib.Path("/sys/fs/ext4") / pathlib.Path(device).name / "reserved_clusters"
            record["fixture_original_reserved_clusters"] = int(reserve.read_text())
            reserve.write_text("0\n")
        target = mount / "target"
        if args.recipe_case == "written":
            def deleted_file():
                with open(target, "xb", buffering=0) as output:
                    for _ in range(args.file_bytes // B):
                        output.write(observation.PAYLOAD)
                    os.fsync(output.fileno())
                record["deleted_file_extents"] = fiemap(target)
                target.unlink()
            measure("write_and_delete_old_file", deleted_file)
            unmount("deleted_file_unmount")
            stage("deleted_file_remount", ["mount", "-t", "ext4", "-o",
                                          "noinit_itable,noatime", device, mount])
        available = os.statvfs(mount)
        free_bytes = available.f_bavail * available.f_frsize
        if args.recipe_case == "zero-tail":
            file_size = free_bytes // args.cluster_bytes * args.cluster_bytes
        elif args.file_bytes:
            file_size = args.file_bytes
        else:
            # A whole-volume file cannot fit metadata/reserved blocks. Retain
            # 1 GiB for extent-tree allocation, and respect the 4K ext4 limit.
            alignment = args.cluster_bytes if args.geometry == "bigalloc" else B
            file_size = min(16 * 1024 ** 4 - B, free_bytes - 1024 ** 3) // alignment * alignment
        if file_size <= 0 or file_size > free_bytes:
            raise RuntimeError("target cannot safely fit the reported free-space geometry")
        record.update(file_bytes=file_size, df_available_bytes=free_bytes,
                      file_selection="explicit" if args.file_bytes else "available-minus-1GiB/file-limit/aligned")
        stage("preallocate", [sys.executable, pathlib.Path(__file__).resolve().parents[1] /
                             "tools/preallocate-file.py", target, file_size, "--sync"])
        record["preallocation"] = json.loads((results / "preallocate.output.txt").read_text())
        allocation("preallocated")
        before_fiemap = measure("fiemap_before", lambda: fiemap(target))
        if any(not e["flags"] & observation.UNWRITTEN for e in before_fiemap):
            raise RuntimeError("target contains initialized extents before conversion")
        record["fiemap_before"] = before_fiemap
        if args.recipe_case == "written":
            overlap = sum(max(0, min(old["physical"] + old["length"], new["physical"] + new["length"]) -
                              max(old["physical"], new["physical"]))
                          for old in record["deleted_file_extents"] for new in before_fiemap)
            if not overlap:
                raise RuntimeError("fixture did not reuse the deleted file's physical blocks")
            record["deleted_file_overlap_bytes"] = overlap
        if args.recipe_case == "zero-tail":
            tail = args.capacity_bytes - 65536
            overlap = sum(max(0, min(e["physical"] + e["length"], args.capacity_bytes) -
                              max(e["physical"], tail)) for e in before_fiemap)
            if not overlap or record["device_tail_recipe_states"]["mkfs"] != [2] * 16:
                raise RuntimeError("fixture did not overlap the actual mke2fs ZERO tail")
            record["mke2fs_zero_tail_overlap_bytes"] = overlap
        persist()
        samples = mapped_samples(before_fiemap, positions(file_size, before_fiemap, args.samples,
                                                        args.capacity_bytes))
        measure("zero_read_validation", lambda: file_reads(target, device, samples, True))
        record["zero_samples"] = [dict(s) for s in samples]
        record["zero_read_counter_summary"] = dict(
            samples=len(samples),
            no_reads_proven=sum(s["aggregate_counter_proves_no_reads"] for s in samples),
            aggregate_counter_inconclusive=sum(not s["aggregate_counter_proves_no_reads"] for s in samples))
        if args.demo:
            record["before_compression"] = measure("before_compression", lambda: compression_profile(target))
            if not record["before_compression"]["all_zero"]:
                raise RuntimeError("full preallocated demo file did not read as zeroes")
        stage("filefrag_before", ["filefrag", "-v", target], timeout=60)
        # A mounted invocation must fail before it can write anything. Kernel
        # counters isolate the attempted tool from mount/unmount bookkeeping.
        if args.negative_tests:
            stage("quiesce", ["sync", "-f", mount])
            before_writes = (pathlib.Path("/sys/block") / pathlib.Path(device).name / "stat").read_text().split()[6]
            before_allocation = allocation("before_mounted_rejection")
            rejection = stage("reject_mounted", [materializer, "materialize", "--device", device,
                              "--path", "/target", "--genblock-config", config,
                              "--confirm-offline-metadata-change"], required=False)
            after_writes = (pathlib.Path("/sys/block") / pathlib.Path(device).name / "stat").read_text().split()[6]
            if rejection["exit_status"] != 1 or before_writes != after_writes or \
                    allocation("after_mounted_rejection") != before_allocation or fiemap(target) != before_fiemap:
                raise RuntimeError("mounted rejection mutated the device")
            def fixtures():
                with open(mount / "sparse", "wb") as output:
                    output.truncate(1024 ** 2)
                hole = mount / "hole"
                with open(hole, "wb") as output:
                    output.truncate(3 * 1024 ** 2)
                subprocess.run(["fallocate", "--length", str(1024 ** 2), hole], check=True)
                subprocess.run(["fallocate", "--offset", str(2 * 1024 ** 2),
                                "--length", str(1024 ** 2), hole], check=True)
                for name in ("mixed", "initialized"):
                    with open(mount / name, "wb", buffering=0) as output:
                        output.write(observation.PAYLOAD)
                        os.fsync(output.fileno())
                subprocess.run(["fallocate", "--length", str(1024 ** 2), mount / "mixed"], check=True)
                (mount / "directory").mkdir()
                (mount / "link").symlink_to("target")
                os.mkfifo(mount / "fifo", 0o600)
            measure("create_negative_fixtures", fixtures)
        unmount("unmount")
        stage("e2fsck_before", ["e2fsck", "-fn", device], timeout=180)
        before = tool("inspect", "inspect")
        if not before["eligible"] and not expected_recipe:
            raise RuntimeError("offline target is ineligible")
        if expected_recipe:
            if before["eligible"] or not before["recipe_precheck"]["blocks_by_recipe"].get(str(expected_recipe)):
                raise RuntimeError("recipe fixture was not refused by the supported precheck")
            negative("reject_target_recipe", "/target", ("--confirm-offline-metadata-change",))
        if args.negative_tests:
            ack = ("--confirm-offline-metadata-change",)
            unrelated = work / "unrelated.conf"
            stage("create_unrelated_definition", [binary, "create", unrelated, args.capacity_bytes,
                                                  "--block-size", B, "--seed", 42,
                                                  "--data", work / "unrelated.data",
                                                  "--map", work / "unrelated.map"])
            negative("reject_unrelated_definition", "/target", ack, definition=unrelated)
            for label, path, options in (
                    ("reject_missing_ack", "/target", ()),
                    ("reject_missing_path", "/absent", ack),
                    ("reject_directory", "/directory", ack),
                    ("reject_symlink", "/link", ack),
                    ("reject_fifo", "/fifo", ack),
                    ("reject_sparse", "/sparse", ack),
                    ("reject_hole", "/hole", ack),
                    ("reject_mixed", "/mixed", ack),
                    ("reject_initialized", "/initialized", ack),
                    ("reject_path_inode_mismatch", "/target", (*ack, "--inode", "2"))):
                negative(label, path, options)
                current = tool(label + "_inventory", "inspect")
                if current["extents"] != before["extents"]:
                    raise RuntimeError("rejected operation changed the primary target inventory")
                stage(label + "_e2fsck", ["e2fsck", "-fn", device], timeout=180)
            legacy = work / "legacy.debugfs"
            legacy.write_text("write /dev/null /legacy\nset_inode_field /legacy flags 0\n"
                              "set_inode_field /legacy block[0] 0\nset_inode_field /legacy block[1] 0\n"
                              "set_inode_field /legacy size 4096\n")
            stage("create_legacy_fixture", ["debugfs", "-w", "-f", legacy, device])
            negative("reject_non_extent", "/legacy", ack)
            stage("legacy_e2fsck", ["e2fsck", "-fn", device], timeout=180)
            # These are deliberate fixture changes through debugfs/libext2fs,
            # not raw metadata writes by the materializer. Restore the original
            # clean/feature state before checking the filesystem again.
            for label, change, restore in (
                    ("reject_dirty", "set_super_value state 0", "set_super_value state 1"),
                    ("reject_journal_replay", "feature needs_recovery", "feature ^needs_recovery"),
                    ("reject_unsupported_feature", "feature ea_inode", "feature ^ea_inode")):
                stage(label + "_fixture", ["debugfs", "-w", "-R", change, device])
                negative(label, "/target", ack)
                current = tool(label + "_inventory", "inspect")
                if current["extents"] != before["extents"]:
                    raise RuntimeError("rejected operation changed the primary target inventory")
                stage(label + "_restore", ["debugfs", "-w", "-R", restore, device])
                stage(label + "_e2fsck", ["e2fsck", "-fn", device], timeout=180)
        if before["extent_count"] <= 4096:
            extra = set(s["offset"] for s in samples)
            for e in before["extents"]:
                extra.update((e["logical"] * B, (e["logical"] + e["length"]) * B - B))
            samples = mapped_samples(before_fiemap, extra)
        measure("raw_generated_samples", lambda: raw_samples(device, recipe, samples, mount, expected_recipe))
        record["samples_before"] = [dict(s) for s in samples]
        persist()
        record["map_before"] = measure("map_generated_before",
                                      lambda: all_generated(recipe, before["extents"], expected_recipe))
        dry = tool("dry_run", "materialize", "--dry-run", *overrides)
        if dry["extents"] != before["extents"] or dry["data_block_writes"] != 0:
            raise RuntimeError("dry-run plan disagrees with inspect")
        # Inspect and dry-run must not submit any block-device writes.
        before_alloc = allocation("before_materialize")
        stats = (pathlib.Path("/sys/block") / pathlib.Path(device).name / "stat")
        before_sectors = int(stats.read_text().split()[6])
        tool("materialize", "materialize", "--confirm-offline-metadata-change", *overrides)
        after_sectors = int(stats.read_text().split()[6])
        after = json.loads((results / "materialize.json.result.json").read_text())
        record["tool_result"] = {key: after[key] for key in (
            "status", "extent_count", "extent_tree_depth", "file_size", "allocated_blocks_512",
            "data_block_writes", "conversion_seconds", "preflight_seconds",
            "metadata_io_requested_bytes", "metadata_io_write_calls")}
        if after["status"] != "verified" or after["unwritten_extent_count"] != 0:
            raise RuntimeError("materialization did not initialize every extent")
        for key in ("file_size", "allocated_blocks_512", "extent_count", "extent_tree_depth"):
            if after[key] != before[key]:
                raise RuntimeError("file allocation/identity changed")
        if any(old["logical"] != new["logical"] or old["physical"] != new["physical"] or
               old["length"] != new["length"] for old, new in zip(before["extents"], after["extents"])):
            raise RuntimeError("physical/logical extent mapping changed")
        record["metadata_device_written_bytes"] = (after_sectors - before_sectors) * 512
        after_alloc = allocation("after_materialize")
        record["materialization_physical_growth"] = {
            name: after_alloc[name]["physical_bytes"] - before_alloc[name]["physical_bytes"]
            for name in after_alloc}
        record["recipe_precheck"] = after["recipe_precheck"]
        record["map_after"] = measure("map_generated_after",
                                     lambda: all_generated(recipe, after["extents"], expected_recipe))
        if record["map_before"] != record["map_after"]:
            raise RuntimeError("target recipe states changed")
        stage("e2fsck_after", ["e2fsck", "-fn", device], timeout=180)
        stage("remount", ["mount", "-t", "ext4", "-o", "noinit_itable,noatime", device, mount])
        after_fiemap = measure("fiemap_after", lambda: fiemap(target))
        record["fiemap_after"] = after_fiemap
        if any(e["flags"] & observation.UNWRITTEN for e in after_fiemap):
            raise RuntimeError("mounted filesystem still reports unwritten mappings")
        mapped = mapped_samples(after_fiemap, {s["offset"] for s in samples})
        if any(a["physical"] != b["physical"] for a, b in zip(mapped, samples)):
            raise RuntimeError("remounted FIEMAP physical locations changed")
        for new, sample in zip(mapped, samples):
            sample["unwritten_before"] = sample.pop("unwritten")
            sample["unwritten_after"] = new["unwritten"]
        measure("sample_read_validation", lambda: file_reads(target, device, samples, False,
                                                            allow_zero=expected_recipe == 2))
        if args.demo:
            record["after_compression"] = measure("after_compression", lambda: compression_profile(target))
            after_profile = record["after_compression"]
            if after_profile["all_zero"] or after_profile["input_bytes"] != file_size or \
                    any(size < file_size for size in after_profile["compressed_bytes"].values()):
                raise RuntimeError("demo did not produce the expected incompressible GENERATED contents")
        if args.negative_tests:
            unmount("readonly_test_unmount")
            stage("readonly_test_mount", ["mount", "-t", "ext4", "-o", "ro,noinit_itable,noatime", device, mount])
            before_writes = int(stats.read_text().split()[6])
            rejected = stage("reject_readonly_mounted", [materializer, "materialize", "--device", device,
                             "--path", "/target", "--genblock-config", config,
                             "--confirm-offline-metadata-change"], required=False)
            if rejected["exit_status"] != 1 or int(stats.read_text().split()[6]) != before_writes:
                raise RuntimeError("read-only mounted rejection failed")
        unmount("final_unmount")
        stage("e2fsck_final", ["e2fsck", "-fn", device], timeout=180)
        stage("second_remount", ["mount", "-t", "ext4", "-o", "noinit_itable,noatime", device, mount])
        measure("repeat_sample_validation", lambda: file_reads(target, device, samples, False,
                                                              allow_zero=expected_recipe == 2))
        record["samples"] = samples
        unmount("second_final_unmount")
        record["map_final"] = measure("map_generated_final",
                                     lambda: all_generated(recipe, after["extents"], expected_recipe))
        allocation("final")
        persist()
    except Exception as error:
        record["error"] = sanitize(str(error))
        if data.exists() and recipe.exists():
            allocation("failure")
        failed = True
    finally:
        if mount.is_mount():
            try:
                unmount("cleanup_unmount")
            except Exception as error:
                record["cleanup_error"] = sanitize(str(error))
        if not mount.is_mount():
            try:
                if device is not None and pathlib.Path(device).exists():
                    owned_device()
                result = stage("shutdown", [sys.executable, capacity.__file__, "--_action", "shutdown",
                                            "--context", context], required=False, timeout=40)
                record["cleanup_ok"] = result["status"] == "ok"
            except Exception as error:
                record["cleanup_error"] = sanitize(str(error))
        persist()
        log = work / "backend.log"
        if log.exists():
            with open(log, "rb") as source:
                first = source.read(capacity.OUTPUT_LIMIT // 2)
                if log.stat().st_size > capacity.OUTPUT_LIMIT:
                    source.seek(-capacity.OUTPUT_LIMIT // 2, os.SEEK_END)
                    first += b"\n[backend output capped]\n" + source.read()
                else:
                    first += source.read()
            (results / "backend.output.txt").write_text(sanitize(first.decode(errors="replace")))
        if record["cleanup_ok"]:
            for path in (config, data, recipe, context, work / "backend.log", work / "legacy.debugfs",
                         work / "unrelated.conf", work / "unrelated.data", work / "unrelated.map"):
                path.unlink(missing_ok=True)
            mount.rmdir()
            work.rmdir()
    # Manifests contain no access information, but paths are sanitized only after
    # the live tools have finished using them.
    for path in results.glob("*.json"):
        path.write_text(sanitize(path.read_text()))
    if args.demo and not failed and record["cleanup_ok"]:
        lines = [f"normal ext4: device={args.capacity_bytes} bytes; file={record['file_bytes']} bytes"]
        for label in ("before", "after"):
            profile = record[label + "_compression"]
            sizes = "; ".join(f"{name}={size}" for name, size in profile["compressed_bytes"].items())
            lines.append(f"{label}: all_zero={str(profile['all_zero']).lower()}; {sizes} bytes")
        lines += [f"recipe precheck: {record['recipe_precheck']['blocks_by_recipe']} (0=GENERATED)",
                  "e2fsck -fn: passed before/after/final; remount and repeated read verification: passed",
                  "file size, physical mappings, allocation and target recipes: unchanged",
                  "owned device shutdown and cleanup: passed"]
        transcript = "\n".join(lines) + "\n"
        (results / "demo.txt").write_text(transcript)
        print(transcript, end="")
    print(json.dumps(dict(failed=failed, cleanup_ok=record["cleanup_ok"], file_bytes=record.get("file_bytes"))))
    return 1 if failed or not record["cleanup_ok"] else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", action="store_true")
    parser.add_argument("--binary", required=True)
    parser.add_argument("--materializer", required=True)
    parser.add_argument("--storage", default=tempfile.gettempdir())
    parser.add_argument("--results")
    parser.add_argument("--capacity-bytes", type=int, default=1024 ** 3)
    parser.add_argument("--file-bytes", type=int, default=64 * 1024 ** 2, help="0 selects safe free space/file limit")
    parser.add_argument("--geometry", choices=("normal", "bigalloc"), default="normal")
    parser.add_argument("--cluster-bytes", type=int)
    parser.add_argument("--samples", type=int, default=32)
    parser.add_argument("--negative-tests", action="store_true")
    parser.add_argument("--demo", action="store_true",
                        help="full zero scan and real gzip/zstd/xz sizes for the small normal-ext4 workflow")
    parser.add_argument("--recipe-case", choices=("written", "zero-tail"),
                        help="owned negative fixture; explicitly exercise its dangerous override afterwards")
    parser.add_argument("--host-container-file")
    args = parser.parse_args()
    if args.capacity_bytes <= 0 or args.capacity_bytes % B or args.file_bytes < 0 or \
            args.file_bytes % B or not 1 <= args.samples <= 100000:
        parser.error("capacities must be positive whole blocks; file size 0 means auto; samples must be positive")
    if args.geometry == "normal":
        if args.cluster_bytes is not None:
            parser.error("cluster geometry is only applicable to bigalloc")
        args.cluster_bytes = B
    else:
        args.cluster_bytes = args.cluster_bytes or 65536
        if args.cluster_bytes < B or args.cluster_bytes > 1048576 or \
                args.cluster_bytes & (args.cluster_bytes - 1):
            parser.error("cluster size must be a power of two from 4096 through 1048576")
    if args.demo and (args.capacity_bytes != 1024 ** 3 or args.file_bytes != 64 * 1024 ** 2 or
                      args.geometry != "normal" or args.recipe_case):
        parser.error("--demo requires the default 1 GiB device / 64 MiB normal-ext4 file, no recipe fixture")
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
