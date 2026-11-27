#!/usr/bin/env python3
"""Preallocate a file with Linux fallocate; allocation is not initialization.

Sizes use binary integer suffixes: 1G = 1 GiB, 1T = 1 TiB.
An existing file is preserved unless --replace explicitly permits resetting it.
"""

import argparse
import json
import os
import re
import stat
import subprocess
import sys
import time


def size_bytes(text):
    match = re.fullmatch(r"([0-9]+)([KMGTPE]?)(?:I?B)?", text.upper())
    if not match:
        raise argparse.ArgumentTypeError("use integer bytes or a binary suffix, e.g. 1G, 1TiB")
    value = int(match[1]) * 1024 ** ("KMGTPE".index(match[2]) + 1 if match[2] else 0)
    if not 0 < value < 2 ** 63:
        raise argparse.ArgumentTypeError("size must be positive and fit signed 64-bit file offsets")
    return value


def materialize(path, size, replace=False, sync=False, extents=False):
    record = {"requested_bytes": size, "timings_seconds": {}, "status": "failed"}
    fd = None
    stage = "create_truncate"
    start = time.monotonic()
    try:
        flags = os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW
        if not replace:
            flags |= os.O_EXCL
        fd = os.open(path, flags, 0o600)
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("requires a regular file with exactly one hard link")
        os.ftruncate(fd, 0)
        os.ftruncate(fd, size)
        record["timings_seconds"][stage] = time.monotonic() - start
        stage = "preallocate"
        # Passing the open descriptor prevents pathname replacement from
        # redirecting allocation onto a different file.
        command = ["fallocate", "--length", str(size), "--", f"/proc/self/fd/{fd}"]
        record["allocation_command"] = command
        start = time.monotonic()
        result = subprocess.run(command, pass_fds=(fd,), capture_output=True, text=True)
        record["timings_seconds"][stage] = time.monotonic() - start
        record["allocation_exit_status"] = result.returncode
        if result.returncode:
            raise RuntimeError(result.stderr.strip() or "fallocate failed")
        if sync:
            stage = "sync"
            start = time.monotonic()
            os.fsync(fd)
            record["timings_seconds"][stage] = time.monotonic() - start
        if extents:
            stage = "extent_dump"
            start = time.monotonic()
            result = subprocess.run(["filefrag", "-v", f"/proc/self/fd/{fd}"],
                                    pass_fds=(fd,), stdout=sys.stderr, stderr=sys.stderr)
            record["timings_seconds"][stage] = time.monotonic() - start
            if result.returncode:
                raise RuntimeError("filefrag failed")
        record["status"] = "ok"
    except (OSError, ValueError, RuntimeError) as error:
        record["timings_seconds"].setdefault(stage, time.monotonic() - start)
        record.update(failed_stage=stage, error=str(error))
    finally:
        if fd is not None:
            info = os.fstat(fd)
            record.update(logical_bytes=info.st_size,
                          filesystem_blocks_512=info.st_blocks,
                          filesystem_allocated_bytes=info.st_blocks * 512)
            os.close(fd)
    return record


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file")
    parser.add_argument("size", type=size_bytes)
    parser.add_argument("--replace", action="store_true", help="explicitly reset an existing single-link file")
    parser.add_argument("--sync", action="store_true", help="time fsync separately after allocation")
    parser.add_argument("--extents", action="store_true", help="print filefrag on stderr; can be large")
    args = parser.parse_args()
    result = materialize(args.file, args.size, args.replace, args.sync, args.extents)
    print(json.dumps(result, indent=2))
    return 0 if result["status"] == "ok" else 1


if __name__ == "__main__":
    sys.exit(main())
