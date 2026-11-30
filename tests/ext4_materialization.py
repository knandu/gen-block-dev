"""Explicitly privileged, disposable ext4 file-allocation experiment.

Reuse the capacity collector/lifecycle, not the block engine implementation.
Raw FIEMAP-derived device reads are made only after unmount.
"""

import argparse
import fcntl
import hashlib
import json
import mmap
import os
import pathlib
import random
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import time

import ext4_capacity as capacity

B = 4096
FIEMAP = 0xC020660B
HEADER = struct.Struct("=QQIIII")
EXTENT = struct.Struct("=QQQQQIIII")
UNWRITTEN = 0x800
PAYLOAD = bytes(range(256)) * 16


def mappings(fd, start, length, count=256):
    buffer = bytearray(HEADER.size + EXTENT.size * count)
    HEADER.pack_into(buffer, 0, start, length, 0, 0, count, 0)
    fcntl.ioctl(fd, FIEMAP, buffer, True)
    mapped = HEADER.unpack_from(buffer)[3]
    result = []
    for index in range(mapped):
        values = EXTENT.unpack_from(buffer, HEADER.size + index * EXTENT.size)
        result.append(dict(logical=values[0], physical=values[1], length=values[2], flags=values[5]))
    return result


def extent_summary(path, length):
    count = unwritten = covered = start = 0
    with open(path, "rb") as source:
        while start < length:
            batch = mappings(source.fileno(), start, length - start)
            if not batch:
                break
            for extent in batch:
                count += 1
                unwritten += bool(extent["flags"] & UNWRITTEN)
                covered += min(length, extent["logical"] + extent["length"]) - max(start, extent["logical"])
            end = batch[-1]["logical"] + batch[-1]["length"]
            if end <= start:
                raise RuntimeError("FIEMAP did not advance")
            start = end
            if batch[-1]["flags"] & 1:
                break
    return dict(extents=count, unwritten_extents=unwritten, mapped_bytes=covered)


def direct_read(fd, offset):
    with mmap.mmap(-1, B) as buffer:
        start = time.monotonic()
        count = os.preadv(fd, [buffer], offset)
        elapsed = time.monotonic() - start
        if count != B:
            raise RuntimeError(f"short direct read: {count}")
        return buffer[:], elapsed


def block_stats(device):
    values = (pathlib.Path("/sys/block") / pathlib.Path(device).name / "stat").read_text().split()
    return int(values[0]), int(values[2])


def file_samples(path, device):
    length = path.stat().st_size
    positions = [0, (length // 2 // B) * B, length - B]
    rng = random.Random(123)
    positions += [rng.randrange(length // B) * B for _ in range(4)]
    result = []
    fd = os.open(path, os.O_RDONLY | os.O_DIRECT)
    try:
        for offset in positions:
            candidates = mappings(fd, offset, B, 8)
            extent = next((item for item in candidates
                           if item["logical"] <= offset < item["logical"] + item["length"]), None)
            first, first_elapsed = direct_read(fd, offset)
            before = block_stats(device)
            data, elapsed = direct_read(fd, offset)
            after = block_stats(device)
            result.append(dict(offset=offset, extent=extent, file_zero=data == bytes(B),
                               file_sha256=hashlib.sha256(data).hexdigest(),
                               first_read_seconds=first_elapsed,
                               read_seconds=elapsed, device_read_ios=after[0] - before[0],
                               device_read_sectors=after[1] - before[1]))
            if first != data:
                raise RuntimeError("file changed between representative reads")
    finally:
        os.close(fd)
    return result


def generated(seed, lba):
    mask = 2 ** 64 - 1

    def mix(value):
        value = ((value ^ (value >> 30)) * 0xbf58476d1ce4e5b9) & mask
        value = ((value ^ (value >> 27)) * 0x94d049bb133111eb) & mask
        return value ^ (value >> 31)

    state = seed ^ mix(lba)
    output = bytearray()
    for _ in range(B // 8):
        state = (state + 0x9e3779b97f4a7c15) & mask
        output.extend(struct.pack("<Q", mix(state)))
    return bytes(output)


def offline_samples(samples, device, map_path, data_path, mount):
    if mount.is_mount():
        raise RuntimeError("FIEMAP-derived raw reads require an unmounted filesystem")
    fd = os.open(device, os.O_RDONLY | os.O_DIRECT)
    try:
        with open(map_path, "rb") as recipe, open(data_path, "rb") as backing:
            for sample in samples:
                extent = sample["extent"]
                if extent is None:
                    continue
                if extent["flags"] & (0x2 | 0x4 | 0x8 | 0x80 | 0x100 | 0x200 | 0x400 | 0x2000):
                    raise RuntimeError("unsupported FIEMAP flags for independent device inspection")
                physical = extent["physical"] + sample["offset"] - extent["logical"]
                if physical % B:
                    raise RuntimeError("unaligned physical mapping")
                lba = physical // B
                state = os.pread(recipe.fileno(), 1, lba)[0]
                raw, elapsed = direct_read(fd, physical)
                if state == 0:
                    expected = generated(42, lba)
                elif state == 1:
                    expected = os.pread(backing.fileno(), B, physical)
                elif state == 2:
                    expected = bytes(B)
                else:
                    raise RuntimeError(f"unexpected recipe state {state}")
                if raw != expected:
                    raise RuntimeError("raw device disagrees with independent recipe interpretation")
                sample.update(physical_lba=lba, recipe_state=state,
                              raw_zero=raw == bytes(B), raw_sha256=hashlib.sha256(raw).hexdigest(),
                              raw_read_seconds=elapsed)
                if not extent["flags"] & UNWRITTEN and sample["file_sha256"] != sample["raw_sha256"]:
                    raise RuntimeError("initialized file read differs from mapped device data")
    finally:
        os.close(fd)


def run(args):
    if not args.run:
        raise RuntimeError("explicit --run is required")
    required = ("mkfs.ext4", "mount", "umount", "fallocate", "filefrag", "blockdev",
                "timeout", "truncate", "sync", "e2fsck", "dumpe2fs")
    if os.geteuid() != 0 or not pathlib.Path("/dev/ublk-control").exists() or \
            any(shutil.which(tool) is None for tool in required) or not pathlib.Path("/usr/bin/time").exists():
        print("SKIP: root, ublk support, GNU time, and filesystem utilities are required")
        return 77
    storage = pathlib.Path(args.storage).resolve()
    work = pathlib.Path(tempfile.mkdtemp(prefix="genblock-materialization-", dir=storage))
    results = pathlib.Path(args.results) if args.results else work.parent / (work.name + "-results")
    results.mkdir(parents=True, exist_ok=False)
    binary = pathlib.Path(args.binary).resolve()
    config, data, recipe, mount = (work / name for name in ("disk.conf", "disk.data", "disk.map", "mount"))
    mount.mkdir()
    context = work / "context.json"
    capacity.save_context(context, dict(binary=str(binary), config=str(config),
                                       backend_log=str(work / "backend.log"), mount=str(mount),
                                       capacity_bytes=args.capacity_bytes))
    record = dict(capacity_bytes=args.capacity_bytes, geometry=args.geometry,
                  device_block_size=B, stages={}, cases=[], observations=[], cleanup_ok=False)

    def sanitize(text):
        for actual, replacement in ((str(work), "<case>"), (str(binary), "<genblock>"),
                                    (str(pathlib.Path(__file__).resolve().parents[1]), "<repository>"),
                                    (str(storage), "<storage>"), (os.uname().nodename, "<redacted-host>")):
            text = text.replace(actual, replacement)
        return text

    def persist():
        (results / "result.json").write_text(sanitize(json.dumps(record, indent=2)) + "\n")

    def stage(label, command, required=True, timeout=300):
        result = capacity.timed_run(command, results, label, timeout, sanitize,
                                    48 * 1024 ** 3, (data, recipe), 128 * 1024 ** 3)
        record["stages"][label] = result
        persist()
        if required and result["status"] != "ok":
            raise RuntimeError(f"{label}: {result['status']}, exit {result['exit_status']}")
        return result

    def action(label, name):
        stage(label, [sys.executable, capacity.__file__, "--_action", name, "--context", context], timeout=40)

    def allocation():
        snapshot = {name: path.stat().st_blocks * 512
                    for name, path in (("backing", data), ("map", recipe))}
        if args.host_container_file:
            snapshot["container"] = pathlib.Path(args.host_container_file).stat().st_blocks * 512
        return snapshot

    def sync_file(path, label):
        start = time.monotonic()
        with open(path, "rb") as source:
            os.fsync(source.fileno())
        record["stages"][label] = dict(command=["fsync", "<file>"],
                                       wall_seconds=time.monotonic() - start, exit_status=0)
        persist()

    def inspect(path, label, expected_zero=None):
        samples = file_samples(path, device)
        if expected_zero is not None and any(sample["file_zero"] != expected_zero for sample in samples[:1]):
            raise RuntimeError("unexpected first-block file content")
        stage(label + "_filefrag", ["filefrag", "-v", path], required=False, timeout=30)
        stage(label + "_unmount", ["umount", mount])
        offline_samples(samples, device, recipe, data, mount)
        record["observations"].append(dict(label=label, samples=samples))
        persist()
        stage(label + "_remount", ["mount", "-t", "ext4", "-o", "noinit_itable", device, mount])
        return samples

    failed = False
    try:
        stage("create_device", [binary, "create", config, args.capacity_bytes,
                               "--block-size", B, "--seed", 42, "--data", data, "--map", recipe])
        action("start", "expose")
        device = capacity.load_context(context)["device"]
        features = "64bit,meta_bg,^resize_inode" + (",bigalloc" if args.geometry == "bigalloc-1m" else "")
        mkfs = ["mkfs.ext4", "-F", "-b", "4096", "-i", "4194304", "-O", features,
                "-E", "lazy_itable_init=1,lazy_journal_init=1,nodiscard"]
        if args.geometry == "bigalloc-1m":
            mkfs += ["-C", "1048576"]
        stage("mkfs_dry_run", [*mkfs, "-n", device])
        stage("mkfs", [*mkfs, "-q", device])
        record["after_mkfs"] = allocation()
        stage("geometry", ["dumpe2fs", "-h", device])
        stage("mount", ["mount", "-t", "ext4", "-o", "noinit_itable", device, mount])
        stage("df", ["df", "-B1", "-T", mount])
        probe = mount / "probe"
        stage("truncate_probe", ["truncate", "-s", 8 * 1024 ** 2, probe])
        record["sparse_probe"] = dict(logical_bytes=probe.stat().st_size, blocks_512=probe.stat().st_blocks)
        inspect(probe, "sparse", True)
        stage("truncate_reset", ["truncate", "-s", 0, probe])
        stage("keep_size", ["fallocate", "--keep-size", "--length", 8 * 1024 ** 2, probe])
        sync_file(probe, "keep_size_sync")
        record["keep_size"] = dict(logical_bytes=probe.stat().st_size, blocks_512=probe.stat().st_blocks,
                                   extents=extent_summary(probe, 8 * 1024 ** 2))
        stage("reveal_size", ["truncate", "-s", 8 * 1024 ** 2, probe])
        inspect(probe, "keep_size_revealed", True)
        with open(probe, "r+b", buffering=0) as output:
            start = time.monotonic()
            output.write(PAYLOAD)
            record["stages"]["write_one_block"] = dict(wall_seconds=time.monotonic() - start, bytes=B)
        sync_file(probe, "write_one_block_sync")
        initialized = inspect(probe, "initialized", False)
        if initialized[0]["file_sha256"] != hashlib.sha256(PAYLOAD).hexdigest():
            raise RuntimeError("written probe content differs from the known payload")
        if initialized[0]["device_read_sectors"] < B // 512:
            raise RuntimeError("initialized direct-read positive control did not reach device")
        stage("zero_range", ["fallocate", "--zero-range", "--offset", 0, "--length", B, probe])
        sync_file(probe, "zero_range_sync")
        inspect(probe, "zero_range", True)
        # A partial block must preserve adjacent initialized user bytes.
        with open(probe, "r+b", buffering=0) as output:
            output.write(PAYLOAD)
            os.fsync(output.fileno())
        stage("partial_zero", ["fallocate", "--zero-range", "--offset", 1, "--length", 2, probe])
        sync_file(probe, "partial_zero_sync")
        partial = inspect(probe, "partial_zero", False)
        expected = bytearray(PAYLOAD)
        expected[1:3] = bytes(2)
        if partial[0]["file_sha256"] != hashlib.sha256(expected).hexdigest():
            raise RuntimeError("partial zero-range failed to preserve neighboring bytes")
        stage("remove_probe", ["rm", "--", probe])
        sizes = [1024 ** 2] if args.smoke else \
            [1024 ** 3, 1024 ** 4, 100 * 1024 ** 4, 1024 ** 5, 16 * 1024 ** 4, 16 * 1024 ** 4 - B]
        for index, size in enumerate(sizes):
            label = f"file_{index}_{size}"
            path = mount / label
            stage(label + "_baseline_sync", ["sync", "-f", mount])
            before = allocation()
            tool = pathlib.Path(__file__).resolve().parents[1] / "tools/preallocate-file.py"
            outcome = stage(label, [sys.executable, tool, path, str(size), "--sync"],
                            required=False, timeout=args.allocation_timeout)
            case = dict(requested_bytes=size, command=outcome["command"],
                        operation=outcome, before=before)
            output_path = results / (label + ".output.txt")
            try:
                case["tool"] = json.loads(output_path.read_text())
            except json.JSONDecodeError:
                case["tool"] = None
            sync_file(path, label + "_inspection_sync")
            info = path.stat()
            case.update(logical_bytes=info.st_size, filesystem_allocated_bytes=info.st_blocks * 512)
            if outcome["status"] == "ok":
                case["extents"] = extent_summary(path, size)
                if case["extents"]["mapped_bytes"] < size:
                    raise RuntimeError("successful preallocation contains unmapped holes")
                samples = file_samples(path, device)
                if not all(sample["file_zero"] for sample in samples):
                    raise RuntimeError("fresh preallocation did not read as zero")
                stage(label + "_filefrag", ["filefrag", "-v", path], required=False, timeout=30)
            else:
                samples = []
            stage(label + "_stat", ["stat", "-c", "size=%s blocks512=%b", path])
            stage(label + "_du", ["du", "-B1", path])
            stage(label + "_ls", ["ls", "-ls", path])
            stage(label + "_unmount", ["umount", mount])
            offline_samples(samples, device, recipe, data, mount)
            after = allocation()
            growth = {name: after[name] - before[name] for name in after}
            device_growth = growth["backing"] + growth["map"]
            total = growth.get("container", device_growth)
            case.update(after=after, growth=growth, total_host_growth=total,
                        device_file_growth=device_growth,
                        host_growth_scope="container_file" if args.host_container_file else "backing_and_map",
                        logical_to_host_ratio=size / total
                        if outcome["status"] == "ok" and total > 0 else None, samples=samples)
            record["cases"].append(case)
            persist()
            stage(label + "_remount", ["mount", "-t", "ext4", "-o", "noinit_itable", device, mount])
            stage(label + "_remove", ["rm", "--", path])
        stage("final_unmount", ["umount", mount])
        stage("e2fsck", ["e2fsck", "-fn", device], timeout=180)
    except Exception as error:
        record["error"] = sanitize(str(error))
        failed = True
    finally:
        if mount.is_mount():
            stage("cleanup_unmount", ["umount", mount], required=False, timeout=60)
        if not mount.is_mount():
            result = stage("shutdown", [sys.executable, capacity.__file__, "--_action", "shutdown",
                                       "--context", context], required=False, timeout=40)
            record["cleanup_ok"] = result["status"] == "ok"
        log = work / "backend.log"
        if log.exists():
            raw = log.read_bytes()
            (results / "backend.output.txt").write_text(
                sanitize(raw[:capacity.OUTPUT_LIMIT].decode(errors="replace")))
        persist()
        if record["cleanup_ok"]:
            for path in (config, data, recipe, context, work / "backend.log"):
                path.unlink(missing_ok=True)
            mount.rmdir()
            work.rmdir()
    print(json.dumps(dict(geometry=args.geometry, failed=failed, cleanup_ok=record["cleanup_ok"])))
    return 1 if failed or not record["cleanup_ok"] else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", action="store_true")
    parser.add_argument("--binary", required=True)
    parser.add_argument("--storage", default=tempfile.gettempdir())
    parser.add_argument("--results")
    parser.add_argument("--geometry", choices=("normal", "bigalloc-1m"), default="normal")
    parser.add_argument("--capacity-bytes", type=int, default=1024 ** 5)
    parser.add_argument("--allocation-timeout", type=int, default=300)
    parser.add_argument("--host-container-file", help="also measure the owned outer storage image's physical growth")
    parser.add_argument("--smoke", action="store_true", help="1 GiB device and 1 MiB allocation for opt-in CTest")
    args = parser.parse_args()
    if args.capacity_bytes <= 0 or args.capacity_bytes % B or args.allocation_timeout <= 0:
        parser.error("capacity must be positive whole blocks and timeout must be positive")
    if args.smoke:
        args.capacity_bytes = 1024 ** 3
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    return run(args)


if __name__ == "__main__":
    sys.exit(main())
