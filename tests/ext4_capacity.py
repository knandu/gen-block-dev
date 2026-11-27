"""Opt-in, bounded ext4 experiment on a newly created genblock device.

No lab access/provisioning is part of this harness. Run as root with --run.
Results contain sanitized commands, capped output, GNU time metrics, and stat
allocation checkpoints. Existing filesystems/devices are never selected.
"""

import argparse
import hashlib
import json
import os
import pathlib
import re
import resource
import select
import signal
import subprocess
import sys
import tempfile
import time

BLOCK_SIZE = 4096
OUTPUT_LIMIT = 65536
SMALL_CONTENT = b"genblock ext4 capacity experiment\n" * 7
LARGE_BYTES = 64 * 1024 * 1024
LARGE_CHUNK = bytes(range(256)) * 4096


def time_metrics(text):
    """Keep the original GNU time output as well as parsable numeric fields."""
    result = {}
    for name, key in (
        ("User time (seconds)", "user_seconds"),
        ("System time (seconds)", "system_seconds"),
        ("Maximum resident set size (kbytes)", "max_rss_kib"),
        ("Exit status", "time_exit_status"),
    ):
        match = re.search(re.escape(name) + r":\s*([0-9.]+)", text)
        if match:
            result[key] = float(match[1]) if "seconds" in key else int(match[1])
    return result


def timed_run(command, directory, label, timeout, sanitize=lambda text: text,
              memory_limit=0, allocation_files=(), physical_limit=0):
    directory.mkdir(parents=True, exist_ok=True)
    timing = directory / (label + ".time.txt")
    wrapped = ["/usr/bin/time", "-v", "-o", str(timing), "timeout",
               "--signal=TERM", "--kill-after=5s", str(timeout) + "s", *map(str, command)]

    def limits():
        if memory_limit:
            resource.setrlimit(resource.RLIMIT_AS, (memory_limit, memory_limit))

    start = time.monotonic()
    process = subprocess.Popen(wrapped, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                               start_new_session=True, preexec_fn=limits)
    os.set_blocking(process.stdout.fileno(), False)
    head, tail, total = bytearray(), bytearray(), 0
    budget_exceeded = False
    next_sample = start
    try:
        while True:
            ready = select.select([process.stdout], [], [], 0.1)[0]
            if ready:
                chunk = os.read(process.stdout.fileno(), 65536)
                if not chunk:
                    break
                total += len(chunk)
                if len(head) < OUTPUT_LIMIT // 2:
                    head.extend(chunk[:OUTPUT_LIMIT // 2 - len(head)])
                tail.extend(chunk)
                if len(tail) > OUTPUT_LIMIT // 2:
                    del tail[:-OUTPUT_LIMIT // 2]
            now = time.monotonic()
            if physical_limit and not budget_exceeded and now >= next_sample:
                next_sample = now + 1
                allocated = sum(p.stat().st_blocks * 512 for p in allocation_files if p.exists())
                if allocated > physical_limit:
                    budget_exceeded = True
                    # Signal the owned timeout child, not GNU time, so time can
                    # still report CPU/RSS/exit metrics. timeout stops its group.
                    children = pathlib.Path(f"/proc/{process.pid}/task/{process.pid}/children")
                    for pid in children.read_text().split() if children.exists() else []:
                        os.kill(int(pid), signal.SIGTERM)
        status = process.wait(timeout=10)
    finally:
        process.stdout.close()
        if process.poll() is None:
            # timeout owns a separate process group. Let it terminate the
            # command and apply --kill-after while GNU time collects metrics.
            children = pathlib.Path(f"/proc/{process.pid}/task/{process.pid}/children")
            for pid in children.read_text().split() if children.exists() else []:
                try:
                    os.kill(int(pid), signal.SIGTERM)
                except ProcessLookupError:
                    pass
            try:
                process.wait(timeout=7)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
    elapsed = time.monotonic() - start
    if total <= OUTPUT_LIMIT // 2:
        output = bytes(head)
    elif total <= OUTPUT_LIMIT:
        output = bytes(head) + bytes(tail[-(total - len(head)):])
    else:
        output = bytes(head) + f"\n[output capped; {total} bytes produced]\n".encode() + bytes(tail)
    (directory / (label + ".output.txt")).write_text(
        sanitize(output.decode(errors="replace")), encoding="utf-8")
    original_time = timing.read_text() if timing.exists() else ""
    timing.write_text(sanitize(original_time), encoding="utf-8")
    result = {
        "command": [sanitize(str(part)) for part in command],
        "wall_seconds": elapsed,
        "exit_status": status,
        "status": "storage_budget" if budget_exceeded else
                  "timeout" if status in (124, 137) else "ok" if status == 0 else "failed",
        "timeout_seconds": timeout, "output_bytes": total,
        **time_metrics(original_time),
    }
    return result


def load_context(path):
    return json.loads(pathlib.Path(path).read_text())


def save_context(path, context):
    pathlib.Path(path).write_text(json.dumps(context), encoding="utf-8")


def process_identity(pid):
    try:
        stat = pathlib.Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        return stat[19] if stat[0] != "Z" else None
    except FileNotFoundError:
        return None


def own_backend(context):
    return context.get("pid_start") is not None and \
        process_identity(context["pid"]) == context["pid_start"]


def internal_action(action, path):
    context = load_context(path)
    binary = context["binary"]
    mount = pathlib.Path(context["mount"])
    if action == "expose":
        with open(context["backend_log"], "ab") as log:
            backend = subprocess.Popen([binary, "start", context["config"]],
                                       stdout=subprocess.PIPE, stderr=log, start_new_session=True)
        context.update(pid=backend.pid, pid_start=process_identity(backend.pid), device=None)
        save_context(path, context)
        deadline = time.monotonic() + 25
        try:
            while time.monotonic() < deadline:
                if backend.poll() is not None:
                    raise RuntimeError("backend exited before announcing its device")
                if select.select([backend.stdout], [], [], 0.1)[0]:
                    line = backend.stdout.readline().decode().strip()
                    if re.fullmatch(r"/dev/ublkb[0-9]+", line):
                        context["device"] = line
                        save_context(path, context)
                        size = int(subprocess.check_output(["blockdev", "--getsize64", line]))
                        if size != context["capacity_bytes"]:
                            raise RuntimeError(f"exposed size {size} differs from requested capacity")
                        print(f"exposed_bytes={size}")
                        return
            raise RuntimeError("device exposure timed out")
        finally:
            backend.stdout.close()
    elif action == "shutdown":
        if mount.is_mount():
            raise RuntimeError("refusing to stop a mounted filesystem")
        if own_backend(context):
            if context.get("device"):
                subprocess.run([binary, "stop", context["device"].removeprefix("/dev/ublkb")],
                               check=True, timeout=20)
            else:
                os.kill(context["pid"], signal.SIGTERM)
            deadline = time.monotonic() + 25
            while own_backend(context) and time.monotonic() < deadline:
                time.sleep(0.05)
            if own_backend(context):
                raise RuntimeError("backend did not exit after shutdown")
        if context.get("device") and pathlib.Path(context["device"]).exists():
            raise RuntimeError("test device still exists after shutdown")
        print("backend exited and test device removed")
    elif action in ("semantics", "persistence"):
        if mount.is_mount():
            raise RuntimeError("raw block validation requires an unmounted device")
        last = context["capacity_bytes"] // BLOCK_SIZE - 1
        payload = hashlib.sha256(b"genblock-capacity").digest() * (BLOCK_SIZE // 32)
        fd = os.open(context["device"], os.O_RDWR | os.O_SYNC)
        try:
            if action == "semantics":
                generated = os.pread(fd, BLOCK_SIZE, last * BLOCK_SIZE)
                assert generated == os.pread(fd, BLOCK_SIZE, last * BLOCK_SIZE)
                assert generated != os.pread(fd, BLOCK_SIZE, (last - 1) * BLOCK_SIZE)
                assert len(generated) == BLOCK_SIZE and generated != bytes(BLOCK_SIZE)
                assert os.pwrite(fd, payload, last * BLOCK_SIZE) == BLOCK_SIZE
                os.fsync(fd)
                assert os.pread(fd, BLOCK_SIZE, last * BLOCK_SIZE) == payload
                subprocess.run(["blkdiscard", "--zeroout", "--offset", str(last * BLOCK_SIZE),
                                "--length", str(BLOCK_SIZE), context["device"]], check=True)
                assert os.pread(fd, BLOCK_SIZE, last * BLOCK_SIZE) == bytes(BLOCK_SIZE)
                subprocess.run(["blkdiscard", "--offset", str(last * BLOCK_SIZE),
                                "--length", str(BLOCK_SIZE), context["device"]], check=True)
                assert os.pread(fd, BLOCK_SIZE, last * BLOCK_SIZE) == generated
                os.pwrite(fd, payload, last * BLOCK_SIZE)
                subprocess.run(["blkdiscard", "--zeroout", "--offset", str((last - 1) * BLOCK_SIZE),
                                "--length", str(BLOCK_SIZE), context["device"]], check=True)
                os.fsync(fd)
                context["generated_sha256"] = hashlib.sha256(generated).hexdigest()
                save_context(path, context)
                print("highest-LBA generated/write/ZERO/DISCARD semantics passed")
            else:
                assert os.pread(fd, BLOCK_SIZE, last * BLOCK_SIZE) == payload
                assert os.pread(fd, BLOCK_SIZE, (last - 1) * BLOCK_SIZE) == bytes(BLOCK_SIZE)
                subprocess.run(["blkdiscard", "--offset", str((last - 1) * BLOCK_SIZE),
                                "--length", str(2 * BLOCK_SIZE), context["device"]], check=True)
                assert hashlib.sha256(os.pread(fd, BLOCK_SIZE, last * BLOCK_SIZE)).hexdigest() == \
                    context["generated_sha256"]
                os.fsync(fd)
                print("WRITTEN/ZERO/generated persistence across stop/start passed; raw blocks reset")
        finally:
            os.close(fd)
    elif action == "write_files":
        for name, content, count in (("small", SMALL_CONTENT, 1),
                                     ("large", LARGE_CHUNK, LARGE_BYTES // len(LARGE_CHUNK))):
            with open(mount / name, "xb") as output:
                for _ in range(count):
                    output.write(content)
                output.flush()
                os.fsync(output.fileno())
        print(f"wrote small_bytes={len(SMALL_CONTENT)} large_bytes={LARGE_BYTES}; both fsynced")
    elif action == "read_files":
        assert (mount / "small").read_bytes() == SMALL_CONTENT
        digest = hashlib.sha256()
        with open(mount / "large", "rb") as source:
            for _ in range(LARGE_BYTES // len(LARGE_CHUNK)):
                chunk = source.read(len(LARGE_CHUNK))
                assert chunk == LARGE_CHUNK
                digest.update(chunk)
            assert source.read(1) == b""
        print("exact verification passed; large_sha256=" + digest.hexdigest())
    else:
        raise ValueError(action)


def experiment(args):
    if not args.run or os.geteuid() != 0:
        raise RuntimeError("explicit --run and root are required")
    if args.capacity_bytes < BLOCK_SIZE or args.capacity_bytes % BLOCK_SIZE:
        raise ValueError("capacity must be a positive whole number of 4096-byte blocks")
    binary = pathlib.Path(args.binary).resolve()
    storage = pathlib.Path(args.storage).resolve()
    results = pathlib.Path(args.results).resolve()
    if results.exists():
        raise ValueError("results directory already exists; refusing to overwrite")
    results.mkdir(parents=True)
    work = pathlib.Path(tempfile.mkdtemp(prefix="genblock-ext4-", dir=storage))
    config, data, map_file, mount = (work / name for name in ("disk.conf", "disk.data", "disk.map", "mount"))
    mount.mkdir()
    context_path = work / "context.json"
    context = dict(binary=str(binary), config=str(config), backend_log=str(work / "backend.log"),
                   mount=str(mount), capacity_bytes=args.capacity_bytes)
    save_context(context_path, context)
    replacements = [(str(work), "<case>"), (str(storage), "<storage>"),
                    (str(binary), "<genblock>"), (str(pathlib.Path(__file__).resolve()), "<harness>"),
                    (os.uname().nodename, "<redacted-host>")]

    def sanitize(text):
        for actual, replacement in replacements:
            text = text.replace(actual, replacement)
        return text

    record = dict(capacity_bytes=args.capacity_bytes, device_block_size=BLOCK_SIZE,
                  logical_block_count=args.capacity_bytes // BLOCK_SIZE,
                  expected_map_apparent_bytes=args.capacity_bytes // BLOCK_SIZE,
                  geometry=args.geometry, inode_ratio_bytes=4194304,
                  filesystem_block_size=4096,
                  cluster_size=1048576 if args.geometry == "bigalloc-1m" else 4096,
                  mount_options=args.mount_options, memory_limit_bytes=args.memory_limit_bytes,
                  physical_limit_bytes=args.physical_limit_bytes, stages={}, checkpoints={},
                  usable=False, outcome="incomplete")

    def persist():
        (results / "result.json").write_text(json.dumps(record, indent=2) + "\n")

    def stage(label, command, timeout=None, required=True):
        result = timed_run(command, results, label, timeout or args.stage_timeout,
                           sanitize, args.memory_limit_bytes, (data, map_file),
                           args.physical_limit_bytes)
        record["stages"][label] = result
        persist()
        if required and result["exit_status"] != 0:
            raise RuntimeError(f"{label}: {result['status']} (exit {result['exit_status']})")
        return result

    def action(label, name):
        return stage(label, [sys.executable, pathlib.Path(__file__).resolve(),
                             "--_action", name, "--context", context_path], 40)

    def checkpoint(label):
        start = time.monotonic()
        for path in (data, map_file):
            if path.exists():
                fd = os.open(path, os.O_RDWR)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
        snapshot = {"allocation_sync_wall_seconds": time.monotonic() - start}
        for name, path in (("backing", data), ("map", map_file)):
            if path.exists():
                st = path.stat()
                snapshot[name] = {"apparent_bytes": st.st_size, "physical_bytes": st.st_blocks * 512}
        record["checkpoints"][label] = snapshot
        if map_file.exists() and map_file.stat().st_size != record["expected_map_apparent_bytes"]:
            raise RuntimeError("map file size is not exactly one byte per device block")
        stage("allocation_" + label, ["stat", "-c", "%n size=%s blocks512=%b", data, map_file],
              20, required=False)
        stage("du_" + label, ["du", "-h", data, map_file], 20, required=False)
        stage("du_apparent_" + label, ["du", "--apparent-size", "-h", data, map_file],
              20, required=False)
        persist()

    try:
        stage("create", [binary, "create", config, args.capacity_bytes, "--block-size",
                         BLOCK_SIZE, "--seed", 42, "--data", data, "--map", map_file])
        checkpoint("A_created")
        action("start", "expose")
        action("raw_semantics", "semantics")
        action("raw_stop", "shutdown")
        action("raw_restart", "expose")
        action("raw_persistence", "persistence")
        device = load_context(context_path)["device"]
        features = "64bit,meta_bg,^resize_inode"
        if args.geometry == "bigalloc-1m":
            features += ",bigalloc"
        mkfs = ["mkfs.ext4", "-F", "-b", "4096", "-i", "4194304", "-O", features,
                "-E", "lazy_itable_init=1,lazy_journal_init=1,nodiscard"]
        if args.geometry == "bigalloc-1m":
            mkfs += ["-C", "1048576"]
        stage("mkfs_dry_run", [*mkfs, "-n", device])
        stage("mkfs", [*mkfs, "-q", device])
        checkpoint("B_mkfs")
        stage("filefrag_B", ["filefrag", "-v", data, map_file], 20, required=False)
        stage("geometry", ["dumpe2fs", "-h", device], 30)
        stage("mount", ["mount", "-t", "ext4", "-o", args.mount_options, device, mount])
        checkpoint("C_first_mount")
        stage("df", ["df", "-B1", "-T", mount], 30)
        action("file_write", "write_files")
        checkpoint("D_file_write")
        action("file_read", "read_files")
        stage("unmount", ["umount", mount])
        checkpoint("E_unmount")
        stage("remount", ["mount", "-t", "ext4", "-o", args.mount_options, device, mount])
        action("read_after_remount", "read_files")
        checkpoint("F_remount_read")
        stage("final_unmount", ["umount", mount])
        record["usable"] = True
        check = stage("e2fsck", ["e2fsck", "-fn", device], args.fsck_timeout, required=False)
        checkpoint("G_fsck")
        stage("filefrag_G", ["filefrag", "-v", data, map_file], 20, required=False)
        record["outcome"] = "passed" if check["status"] == "ok" else "usable_fsck_" + check["status"]
    except Exception as error:
        record["error"] = sanitize(str(error))
        failed = list(record["stages"].values())[-1] if record["stages"] else {}
        record["outcome"] = "failed_" + failed.get("status", "unknown")
        if data.exists() and map_file.exists():
            checkpoint("failure")
        else:
            record["checkpoints"]["failure"] = {
                name: {"exists": path.exists(), "physical_bytes": path.stat().st_blocks * 512 if path.exists() else 0}
                for name, path in (("backing", data), ("map", map_file))
            }
    finally:
        cleanup_ok = True
        if mount.is_mount():
            result = stage("cleanup_unmount", ["umount", mount], 40, required=False)
            cleanup_ok = result["status"] == "ok" and not mount.is_mount()
        if cleanup_ok:
            result = stage("shutdown", [sys.executable, pathlib.Path(__file__).resolve(),
                                       "--_action", "shutdown", "--context", context_path],
                           40, required=False)
            cleanup_ok = result["status"] == "ok"
        record["cleanup_ok"] = cleanup_ok
        backend_log = pathlib.Path(context["backend_log"])
        if backend_log.exists():
            raw = backend_log.read_bytes()
            capped = raw if len(raw) <= OUTPUT_LIMIT else raw[:OUTPUT_LIMIT // 2] + raw[-OUTPUT_LIMIT // 2:]
            (results / "backend.output.txt").write_text(sanitize(capped.decode(errors="replace")))
        persist()
        if cleanup_ok:
            # Only the files created in this unique case directory are removed.
            # Never recurse through a mount or through caller-provided storage.
            for path in (config, data, map_file, context_path, backend_log):
                path.unlink(missing_ok=True)
            mount.rmdir()
            work.rmdir()
        else:
            print("cleanup failed; task files preserved for recovery", file=sys.stderr)
    print(json.dumps({key: record[key] for key in ("capacity_bytes", "geometry", "outcome",
                                                  "usable", "cleanup_ok")}))
    return 0 if record["outcome"] == "passed" and record["cleanup_ok"] else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", action="store_true", help="explicitly permit a new disposable root ublk experiment")
    parser.add_argument("--binary")
    parser.add_argument("--storage")
    parser.add_argument("--results")
    parser.add_argument("--capacity-bytes", type=int)
    parser.add_argument("--geometry", choices=("normal", "bigalloc-1m"), default="normal")
    parser.add_argument("--stage-timeout", type=int, default=300)
    parser.add_argument("--fsck-timeout", type=int, default=180)
    parser.add_argument("--physical-limit-bytes", type=int, default=128 * 1024 ** 3)
    parser.add_argument("--memory-limit-bytes", type=int, default=48 * 1024 ** 3)
    parser.add_argument("--mount-options", default="noinit_itable")
    parser.add_argument("--_action", help=argparse.SUPPRESS)
    parser.add_argument("--context", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args._action:
        internal_action(args._action, args.context)
        return 0
    if not all((args.binary, args.storage, args.results, args.capacity_bytes)):
        parser.error("--binary, --storage, --results and --capacity-bytes are required")
    if min(args.stage_timeout, args.fsck_timeout, args.physical_limit_bytes, args.memory_limit_bytes) <= 0:
        parser.error("timeouts and resource limits must be positive")
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    return experiment(args)


if __name__ == "__main__":
    sys.exit(main())
