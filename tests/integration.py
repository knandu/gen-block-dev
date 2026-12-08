"""Opt-in root test. Only formats the device created by this process."""

import os
import json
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
    directory_mode = "--directory" in sys.argv[2:]
    creator = binary
    if "--legacy-binary" in sys.argv[2:]:
        creator = str(pathlib.Path(sys.argv[sys.argv.index("--legacy-binary") + 1]).resolve())
    with tempfile.TemporaryDirectory(prefix="genblock-integration-") as directory:
        root = pathlib.Path(directory)
        config = root / ("volume" if directory_mode else "disk.conf")
        mountpoint = root / "mount"
        mountpoint.mkdir()

        def run(*args):
            return subprocess.run(list(map(str, args)), check=True, capture_output=True, text=True, timeout=45)

        options = ("--directory",) if directory_mode else ()
        run(creator, "create", config, 268435456, "--seed", 123, *options)
        config_file = config / "volume.conf" if directory_mode else config
        assert config_file.read_text().startswith("genblock 2\n" if directory_mode else "genblock 1\n")
        run(creator, "read", config, 32, root / "expected")
        expected = (root / "expected").read_bytes()
        log = open(root / "backend.log", "w+")
        def start_backend(executable):
            process = subprocess.Popen([executable, "start", str(config)], stdout=subprocess.PIPE,
                                       stderr=log, text=True)
            try:
                deadline = time.monotonic() + 20
                while time.monotonic() < deadline:
                    if process.poll() is not None:
                        log.seek(0)
                        raise RuntimeError(f"backend exited: {log.read()}")
                    if select.select([process.stdout], [], [], 0.1)[0]:
                        line = process.stdout.readline().strip()
                        if re.fullmatch(r"/dev/ublkb[0-9]+", line):
                            device = pathlib.Path(line)
                            while not device.exists() and time.monotonic() < deadline:
                                time.sleep(0.05)
                            assert device.exists(), "announced device did not appear"
                            return process, device
                raise RuntimeError("backend did not announce its device")
            except BaseException:
                if process.poll() is None:
                    process.terminate()
                    try:
                        process.wait(timeout=15)
                    except subprocess.TimeoutExpired:
                        process.kill()
                        process.wait()
                process.stdout.close()
                raise

        backend = None
        fd = None
        device = None
        mounted = False
        try:
            assert json.loads(run(binary, "inspect", config).stdout)["attached"] is False
            backend, device = start_backend(creator)
            assert json.loads(run(binary, "inspect", config).stdout)["attached"] is True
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
            os.close(fd)
            fd = None
            run(creator, "stop", int(device.name.removeprefix("ublkb")))
            assert backend.wait(timeout=15) == 0
            backend.stdout.close()
            run(binary, "read", config, 32, root / "reopened")
            assert (root / "reopened").read_bytes() == b"T" * 4096
            backend, device = start_backend(binary)
            wrong_owner = subprocess.run(
                [binary, "stop", device.name.removeprefix("ublkb"), "--expected-pid", "2147483647"],
                capture_output=True, text=True, timeout=15)
            assert wrong_owner.returncode != 0 and "another process" in wrong_owner.stderr
            assert backend.poll() is None
            live_cleanup = subprocess.run(
                [binary, "cleanup", device.name.removeprefix("ublkb"), "--expected-pid", str(backend.pid)],
                capture_output=True, text=True, timeout=15)
            assert live_cleanup.returncode != 0 and "live or differently owned" in live_cleanup.stderr
            assert backend.poll() is None
            fd = os.open(device, os.O_RDWR | os.O_SYNC)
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
            run(binary, "stop", int(device.name.removeprefix("ublkb")),
                "--expected-pid", backend.pid)
            assert backend.wait(timeout=15) == 0
            run(binary, "cleanup", int(device.name.removeprefix("ublkb")),
                "--expected-pid", backend.pid)
            deadline = time.monotonic() + 5
            while device.exists() and time.monotonic() < deadline:
                time.sleep(0.05)
            assert not device.exists(), "ublk device was not deleted"
            assert json.loads(run(binary, "inspect", config).stdout)["attached"] is False
            if directory_mode:
                run(binary, "delete", config)
                assert not config.exists()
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
            if backend is not None and backend.poll() is None:
                backend.terminate()
                try:
                    backend.wait(timeout=15)
                except subprocess.TimeoutExpired:
                    backend.kill()
                    backend.wait()
            if backend is not None:
                backend.stdout.close()
            log.close()
    print("PASS discard_zeroes_data=0; discard and write-zeroes advertised and independently verified")
    print("PASS ublk read/write/flush/discard/zero/ext4/mount/teardown")
    print(f"PASS {'directory v2' if directory_mode else 'legacy v1'} stop/reopen with current engine")
    return 0


if __name__ == "__main__":
    sys.exit(main())
