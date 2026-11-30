"""Opt-in root test. Only formats the device created by this process."""

import os
import pathlib
import re
import select
import shutil
import subprocess
import sys
import tempfile
import time


def main():
    if os.geteuid() != 0 or not pathlib.Path("/dev/ublk-control").exists():
        print("SKIP: requires root and /dev/ublk-control (CONFIG_BLK_DEV_UBLK)")
        return 77
    for command in ("blkdiscard", "blockdev", "mkfs.ext4", "mount", "umount"):
        if not shutil.which(command):
            print(f"SKIP: missing {command}")
            return 77
    binary = str(pathlib.Path(sys.argv[1]).resolve())
    with tempfile.TemporaryDirectory(prefix="genblock-integration-") as directory:
        root = pathlib.Path(directory)
        config = root / "disk.conf"
        mountpoint = root / "mount"
        mountpoint.mkdir()

        def run(*args):
            return subprocess.run(list(map(str, args)), check=True, capture_output=True, text=True, timeout=45)

        run(binary, "create", config, 268435456, "--seed", 123)
        run(binary, "read", config, 32, root / "expected")
        expected = (root / "expected").read_bytes()
        log = open(root / "backend.log", "w+")
        backend = subprocess.Popen([binary, "start", str(config)], stdout=subprocess.PIPE,
                                   stderr=log, text=True)
        fd = None
        device = None
        mounted = False
        try:
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline:
                if backend.poll() is not None:
                    log.seek(0)
                    raise RuntimeError(f"backend exited: {log.read()}")
                if select.select([backend.stdout], [], [], 0.1)[0]:
                    line = backend.stdout.readline().strip()
                    if re.fullmatch(r"/dev/ublkb[0-9]+", line):
                        device = pathlib.Path(line)
                        break
            assert device is not None, "backend did not announce its device"
            while not device.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            assert run("blockdev", "--getdiscardzeroes", device).stdout.strip() == "0"
            queue = pathlib.Path("/sys/block") / device.name / "queue"
            assert int((queue / "discard_max_bytes").read_text()) > 0
            assert int((queue / "write_zeroes_max_bytes").read_text()) > 0
            fd = os.open(device, os.O_RDWR | os.O_SYNC)
            offset = 32 * 4096
            assert os.pread(fd, 4096, offset) == expected
            assert os.pread(fd, 4096, offset) == expected
            assert os.pwrite(fd, b"T" * 4096, offset) == 4096
            os.fsync(fd)
            assert os.pread(fd, 4096, offset) == b"T" * 4096
            run("blkdiscard", "--offset", offset, "--length", 4096, device)
            assert os.pread(fd, 4096, offset) == expected
            run("blkdiscard", "--zeroout", "--offset", offset, "--length", 4096, device)
            assert os.pread(fd, 4096, offset) == bytes(4096)
            os.close(fd)
            fd = None
            run("mkfs.ext4", "-F", "-q", device)
            run("mount", device, mountpoint)
            mounted = True
            payload = b"genblock mounted filesystem\n" * 1000
            with open(mountpoint / "test", "wb") as output:
                output.write(payload)
                output.flush()
                os.fsync(output.fileno())
            assert (mountpoint / "test").read_bytes() == payload
            run("umount", mountpoint)
            mounted = False
            run(binary, "stop", int(device.name.removeprefix("ublkb")))
            assert backend.wait(timeout=15) == 0
            deadline = time.monotonic() + 5
            while device.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            assert not device.exists(), "ublk device was not deleted"
        finally:
            if fd is not None:
                os.close(fd)
            if mounted:
                # Never remove a temp directory while it contains a live mount.
                try:
                    run("umount", mountpoint)
                except Exception:
                    print(f"ERROR: unmount failed; preserving test directory {root}", file=sys.stderr)
                    os._exit(1)
            if backend.poll() is None:
                backend.terminate()
                try:
                    backend.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    backend.kill()
                    backend.wait()
            backend.stdout.close()
            log.close()
    print("PASS discard_zeroes_data=0; discard and write-zeroes advertised and independently verified")
    print("PASS ublk read/write/flush/discard/zero/ext4/mount/teardown")
    return 0


if __name__ == "__main__":
    sys.exit(main())
