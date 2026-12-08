"""Root-only recovery tests. Only touch devices/volumes created by this run."""

import errno
import fcntl
import hashlib
import json
import mmap
import os
import pathlib
import select
import signal
import struct
import subprocess
import sys
import tempfile
import threading
import time
import uuid

BINARY, ADAPTER, PROBE = map(lambda value: str(pathlib.Path(value).resolve()), sys.argv[1:])
RUNTIME = ".genblock-runtime"


def run(*args, check=True):
    return subprocess.run(list(map(str, args)), capture_output=True, text=True, timeout=30, check=check)


def wait_for(predicate, message, seconds=15):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(.005)
    raise AssertionError(message)


def pattern(block, generation):
    head = struct.pack("<QQ", block, generation)
    body = (head + hashlib.sha256(head).digest() * 127)[:4064].ljust(4064, b"!")
    return body + hashlib.sha256(body).digest()


def pending(function):
    outcome = {}

    def execute():
        start = time.monotonic()
        try:
            outcome["bytes"] = function()
        except OSError as error:
            outcome["errno"] = error.errno
        outcome["latency"] = time.monotonic() - start
        outcome["finished"] = time.monotonic()

    worker = threading.Thread(target=execute, daemon=True)
    worker.start()
    return worker, outcome


class Volume:
    def __init__(self, root, name, recoverable=True, production=False, detach=False):
        self.root = root / name
        self.root.mkdir()
        self.volume = self.root / "volume"
        self.gate = self.root / "gate"
        self.record = self.volume / RUNTIME
        self.processes = []
        self.fd = None
        self.device = None
        self.device_id = None
        self.recoverable = recoverable
        self.log = (self.root / "backend.log").open("w+")
        run(BINARY, "create", self.volume, 16777216, "--directory", "--seed", 123)
        generated = self.root / "generated"
        run(BINARY, "read", self.volume, 1001, generated)
        self.generated = generated.read_bytes()
        options = ["--recoverable"] if recoverable else []
        if detach:
            options.append("--detach-on-signal")
        self.backend = self.launch([BINARY if production else ADAPTER, "start", self.volume, *options])
        self.original = self.info()
        self.fd = os.open(self.device, os.O_RDWR | os.O_DIRECT)
        self.write_buffer = mmap.mmap(-1, 4096)
        self.read_buffer = mmap.mmap(-1, 4096)

    def spawn(self, args):
        process = subprocess.Popen(list(map(str, args)), stdout=subprocess.PIPE,
                                   stderr=self.log, text=True,
                                   env={**os.environ, "GENBLOCK_TEST_IO_GATE": str(self.gate)})
        self.processes.append(process)
        return process

    def announcement(self, process):
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            if select.select([process.stdout], [], [], .05)[0]:
                line = process.stdout.readline().strip().removeprefix("fresh ")
                if line.startswith("/dev/ublkb") and line[10:].isdigit():
                    if self.device is None:
                        self.device = pathlib.Path(line)
                        self.device_id = int(line.removeprefix("/dev/ublkb"))
                    assert line == str(self.device), "device ID changed during recovery"
                    return process
            if process.poll() is not None:
                self.log.flush()
                raise AssertionError(f"server exited {process.returncode}: "
                                     f"{self.root.joinpath('backend.log').read_text()}")
        raise AssertionError(f"server announcement timed out: pid={process.pid}")

    def launch(self, args):
        return self.announcement(self.spawn(args))

    def info(self):
        return json.loads(run(PROBE, self.device_id).stdout)

    def quiesced(self):
        def waiting():
            info = self.info()
            return info if info["state"] == 2 else None
        return wait_for(waiting, "device did not reach QUIESCED")

    def write(self, block, data):
        self.write_buffer[:] = data
        return os.pwrite(self.fd, self.write_buffer, block * 4096)

    def read(self, block):
        size = os.preadv(self.fd, [self.read_buffer], block * 4096)
        assert size == 4096, f"successful short/zero read: {size}"
        return bytes(self.read_buffer)

    def crash(self):
        os.kill(self.backend.pid, signal.SIGKILL)
        self.backend.wait(timeout=10)
        self.backend.stdout.close()
        return self.quiesced()

    def recover(self, race=False):
        args = [ADAPTER, "recover", "--volume", self.volume]
        if race:
            candidates = [self.spawn(args), self.spawn(args)]
            wait_for(lambda: sum(p.poll() is None for p in candidates) == 1,
                     "concurrent recover did not choose exactly one winner")
            winner = next(p for p in candidates if p.poll() is None)
            loser = next(p for p in candidates if p is not winner)
            assert loser.returncode != 0, "both recover commands succeeded"
            loser.stdout.close()
            self.backend = self.announcement(winner)
        else:
            self.backend = self.launch(args)

    def refusal(self, contains=None):
        before = self.info()
        result = run(BINARY, "recover", "--volume", self.volume, check=False)
        assert result.returncode != 0, "invalid recovery unexpectedly succeeded"
        if contains:
            assert contains in result.stderr, result.stderr
        assert self.info() == before, "refused recovery modified the kernel device"

    def alter_record(self, key, value):
        text = self.record.read_text()
        lines = text.splitlines()
        self.record.write_text("\n".join(
            key + " " + str(value) if line.startswith(key + " ") else line
            for line in lines) + "\n")
        return text

    def close_io(self):
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None
            self.write_buffer.close()
            self.read_buffer.close()

    def orderly(self):
        self.close_io()
        self.backend.terminate()
        assert self.backend.wait(timeout=10) == 0, "SIGTERM did not stop cleanly"
        self.backend.stdout.close()
        assert not self.device.exists() and not self.record.exists()
        assert not pathlib.Path(f"/dev/ublkc{self.device_id}").exists()
        run(BINARY, "delete", self.volume)
        assert not self.volume.exists()

    def cleanup(self):
        # Close our application descriptor before synchronously waiting for DEL_DEV.
        self.close_io()
        if self.gate.exists():
            print("cleanup exact owned gate", self.gate, flush=True)
            self.gate.unlink()
        for process in self.processes:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait(timeout=10)
            process.stdout.close()
        if self.device_id is not None and pathlib.Path(f"/dev/ublkc{self.device_id}").exists():
            info = self.info()
            if info["state"] == 2:
                print("cleanup exact owned waiting device", info, flush=True)
                assert info["pid"] in {p.pid for p in self.processes}, info
                assert info["flags"] == self.original["flags"] and info["sectors"] == 32768
                run(BINARY, "stop", "--volume", self.volume)
            else:
                assert info["state"] == 0 and info["pid"] == -1, info
                assert info["flags"] == self.original["flags"] and info["sectors"] == 32768
                print("cleanup exact owned inactive device", info, flush=True)
                run(PROBE, self.device_id, info["state"], info["pid"], info["flags"], info["sectors"])
        self.log.close()


def cycles(volume):
    expected = {}
    pauses, latencies = [], []
    for cycle in range(20):
        for block in range(cycle * 32, cycle * 32 + 32):
            data = pattern(block, cycle + 1)
            assert volume.write(block, data) == 4096
            expected[block] = data
        operation = ("write", "discard", "zero")[cycle] if cycle < 3 else "write"
        block = 1000 + cycle
        if operation != "write":
            assert volume.write(block, pattern(block, 1)) == 4096
        (volume.root / "acknowledged.json").write_text(json.dumps({
            n: hashlib.sha256(value).hexdigest() for n, value in expected.items()
        }))
        volume.gate.write_text(operation)
        entered = pathlib.Path(str(volume.gate) + ".entered")
        if entered.exists():
            entered.unlink()
        if operation == "write":
            data = pattern(block, cycle + 2)
            thread, outcome = pending(lambda: volume.write(block, data))
            expected[block] = data
        else:
            command = 0x1277 if operation == "discard" else 0x127F
            thread, outcome = pending(lambda: fcntl.ioctl(
                volume.fd, command, bytearray(struct.pack("QQ", block * 4096, 4096)), True))
            expected[block] = volume.generated if operation == "discard" else bytes(4096)
        wait_for(entered.exists, "request did not reach the post-apply/pre-ack gate")
        killed = time.monotonic()
        info = volume.crash()
        assert info["id"] == volume.device_id and info["pid"] == volume.backend.pid
        reader, read_outcome = pending(lambda: os.preadv(volume.fd, [volume.read_buffer], 0))
        time.sleep(.05)
        assert thread.is_alive() and reader.is_alive(), "I/O failed instead of waiting"
        if cycle == 0:
            original_config = (volume.volume / "volume.conf").read_text()
            (volume.volume / "volume.conf").write_text(original_config.replace(
                json.loads(run(BINARY, "inspect", volume.volume).stdout)["volume_id"], str(uuid.uuid4())))
            volume.refusal("UUID mismatch")
            (volume.volume / "volume.conf").write_text(original_config)
            saved = volume.alter_record("server_pid", 2147483647)
            volume.refusal("PID mismatch")
            volume.record.write_text(saved)
            saved = volume.alter_record("diskseq", 18446744073709551615)
            volume.refusal("incarnation mismatch")
            volume.record.write_text(saved)
            params = next(line for line in saved.splitlines() if line.startswith("parameters ")).split()[1:]
            params[8] = str(int(params[8]) + 8)
            saved = volume.alter_record("parameters", " ".join(params))
            volume.refusal("parameters mismatch")
            volume.record.write_text(saved)
            print("PASS UUID/PID/incarnation/parameter refusals; device unchanged", flush=True)
        volume.gate.unlink()
        volume.recover(race=cycle == 9)
        thread.join(timeout=10)
        reader.join(timeout=10)
        assert not thread.is_alive() and not reader.is_alive(), "replayed I/O hung"
        assert "errno" not in outcome and outcome["bytes"] == (4096 if operation == "write" else 0), outcome
        assert read_outcome.get("bytes") == 4096, read_outcome
        applied = pathlib.Path(str(volume.gate) + ".applied").read_text().splitlines()
        assert f"{volume.backend.pid} {operation} {block * 8}" in applied, "request was not replayed"
        for number, data in expected.items():
            actual = volume.read(number)
            if actual != data:
                print(f"TORN OR MISMATCHED BLOCK {number}: expected={data.hex()} actual={actual.hex()}",
                      flush=True)
                raise AssertionError("acknowledged/replayed data mismatch")
        pauses.append(outcome["finished"] - killed)
        latencies.append(outcome["latency"])
        assert volume.info()["pid"] == volume.backend.pid
        assert volume.info()["flags"] & 24 == 24
        if cycle == 0:
            volume.refusal()
        print(f"PASS cycle={cycle + 1} replay={operation} same_id={volume.device_id} "
              f"pause={pauses[-1]:.6f}s latency={latencies[-1]:.6f}s "
              f"blocks_verified={len(expected)}", flush=True)
    volume.orderly()
    print(f"PASS 20 cycles; max_pause={max(pauses):.6f}s max_latency={max(latencies):.6f}s; "
          "pending write/discard/zero replay; concurrent recovery has exactly one winner; "
          "SIGTERM removes record/device", flush=True)


def main():
    if os.geteuid() != 0 or not pathlib.Path("/dev/ublk-control").exists():
        print("SKIP requires root and ublk")
        return 77
    baseline = set(pathlib.Path("/dev").glob("ublk[bc][0-9]*"))
    with tempfile.TemporaryDirectory(prefix="genblock-recovery-") as directory:
        root = pathlib.Path(directory)
        volumes = []
        try:
            volume = Volume(root, "cycles")
            volumes.append(volume)
            cycles(volume)
            for recoverable in (False, True):
                volume = Volume(root, "term-" + str(recoverable), recoverable, production=True)
                volumes.append(volume)
                if not recoverable:
                    assert volume.info()["flags"] & 24 == 0
                    assert not volume.record.exists()
                    volume.refusal()
                volume.orderly()
            print("PASS production SIGTERM (default/recoverable); non-recoverable refusal", flush=True)
            volume = Volume(root, "detach", production=True, detach=True)
            volumes.append(volume)
            assert volume.write(0, pattern(0, 1)) == 4096
            volume.backend.terminate()
            assert volume.backend.wait(timeout=10) == 0
            volume.quiesced()
            volume.backend = volume.launch([BINARY, "recover", "--volume", volume.volume])
            assert volume.read(0) == pattern(0, 1)
            volume.orderly()
            print("PASS explicit SIGTERM detach + production recover", flush=True)
            volume = Volume(root, "restart-missing", production=True)
            volumes.append(volume)
            assert volume.write(0, pattern(0, 9)) == 4096
            os.fsync(volume.fd)
            saved_record = volume.record.read_text()
            volume.close_io()
            volume.backend.terminate()
            assert volume.backend.wait(timeout=10) == 0
            volume.record.write_text(saved_record)
            run(BINARY, "stop", "--volume", volume.volume)
            assert not volume.record.exists() and not volume.device.exists()
            volume.record.write_text(saved_record)
            volume.backend = volume.launch([BINARY, "recover", "--volume", volume.volume,
                                            "--restart-if-missing"])
            volume.fd = os.open(volume.device, os.O_RDWR | os.O_DIRECT)
            volume.write_buffer = mmap.mmap(-1, 4096)
            volume.read_buffer = mmap.mmap(-1, 4096)
            assert volume.read(0) == pattern(0, 9)
            volume.orderly()
            print("PASS missing-device unstage/reconciliation preserves flushed data", flush=True)
            volume = Volume(root, "failed-takeover", production=True)
            volumes.append(volume)
            assert volume.write(0, pattern(0, 1)) == 4096
            volume.crash()
            failed = subprocess.run([ADAPTER, "recover", "--volume", str(volume.volume)],
                                    capture_output=True, text=True, timeout=10,
                                    env={**os.environ, "GENBLOCK_TEST_FAIL_RECOVERY": "1"})
            assert failed.returncode != 0 and "preserving device" in failed.stderr, failed
            volume.quiesced()
            assert volume.device.exists()
            retry = volume.spawn([BINARY, "recover", "--volume", volume.volume])
            if select.select([retry.stdout], [], [], 10)[0] and retry.stdout.readline().strip() == str(volume.device):
                volume.backend = retry
                assert volume.read(0) == pattern(0, 1)
                volume.orderly()
                print("PASS interrupted recovery setup can be retried", flush=True)
            else:
                assert retry.wait(timeout=10) != 0
                assert volume.device.exists() and volume.info()["state"] == 2
                print("LIMIT interrupted recovery before queue setup: retry refused; "
                      "device remains waiting, not deleted; operator action required", flush=True)
                volume.close_io()
                print("confirmed owned incomplete-recovery stop target", volume.info(), flush=True)
                run(BINARY, "stop", "--volume", volume.volume)
                saved = volume.root / "acknowledged-block"
                run(BINARY, "read", volume.volume, 0, saved)
                assert saved.read_bytes() == pattern(0, 1)
                run(BINARY, "delete", volume.volume)
            print("PASS failed recovery setup never deletes the device; acknowledged data retained", flush=True)
            volume = Volume(root, "fail-io", production=True)
            volumes.append(volume)
            assert volume.write(0, pattern(0, 1)) == 4096
            volume.crash()
            reader, read_outcome = pending(lambda: os.preadv(volume.fd, [volume.read_buffer], 0))
            writer, write_outcome = pending(lambda: volume.write(1, pattern(1, 1)))
            time.sleep(.1)
            assert reader.is_alive() and writer.is_alive(), "requests did not wait for recovery"
            volume.backend = volume.launch([BINARY, "recover", "--volume", volume.volume, "--fail-io"])
            for worker, outcome in ((reader, read_outcome), (writer, write_outcome)):
                worker.join(timeout=10)
                assert not worker.is_alive() and outcome.get("errno") == errno.EIO, outcome
            for _ in range(20):
                for operation in (lambda: os.preadv(volume.fd, [volume.read_buffer], 0),
                                  lambda: volume.write(1, pattern(1, 2))):
                    try:
                        result = operation()
                    except OSError as error:
                        assert error.errno == errno.EIO, error
                    else:
                        raise AssertionError(f"fail mode returned successful I/O: {result}")
            assert volume.info()["state"] == 1 and volume.device.exists()
            volume.orderly()
            print("PASS fail-io: pending + 20 later reads/writes on held descriptor EIO, never EOF; unstage removes device",
                  flush=True)
            volume = Volume(root, "delete", production=True)
            volumes.append(volume)
            volume.crash()
            thread, outcome = pending(lambda: os.preadv(volume.fd, [volume.read_buffer], 0))
            time.sleep(.1)
            assert thread.is_alive()
            print("confirmed owned waiting delete target", volume.info(), flush=True)
            stop = volume.spawn([BINARY, "stop", "--volume", volume.volume])
            thread.join(timeout=10)
            assert not thread.is_alive() and outcome.get("errno") in (errno.EIO, errno.ENODEV), outcome
            wait_for(lambda: not volume.device.exists(), "stopped device node was not removed")
            later, later_outcome = pending(lambda: os.preadv(volume.fd, [volume.read_buffer], 0))
            later.join(timeout=5)
            assert not later.is_alive(), "subsequent read on removed device hung"
            print("OBSERVATION subsequent read on held, removed-device descriptor:", later_outcome,
                  flush=True)
            volume.close_io()
            assert stop.wait(timeout=10) == 0
            assert not volume.device.exists() and not volume.record.exists()
            print("PASS deleting waiting device: pending read fails errno=" + str(outcome["errno"]),
                  flush=True)
            volume = Volume(root, "default-crash", recoverable=False, production=True)
            volumes.append(volume)
            os.kill(volume.backend.pid, signal.SIGKILL)
            volume.backend.wait(timeout=10)
            volume.close_io()
            wait_for(lambda: not volume.device.exists(), "default crash retained block device")
            wait_for(lambda: volume.info()["state"] == 0, "default device did not finish stopping")
            volume.refusal()
            print("PASS default abrupt exit still removes block device; recovery refused", flush=True)
        finally:
            try:
                for volume in reversed(volumes):
                    volume.cleanup()
                assert set(pathlib.Path("/dev").glob("ublk[bc][0-9]*")) == baseline, "ublk allocation leak"
            except BaseException as error:
                print(f"ERROR: cleanup failed ({error}); preserving exact test directory {root}",
                      file=sys.stderr, flush=True)
                os._exit(1)
        assert set(pathlib.Path("/dev").glob("ublk[bc][0-9]*")) == baseline, "ublk allocation leak"
    print("PASS recovery test cleanup; no leaked devices or backends", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
