"""Nonprivileged CLI lifecycle and persistent definition checks."""

import pathlib
import fcntl
import json
import os
import subprocess
import sys
import tempfile
import uuid


def inspect_tests(binary):
    def inspect(path, ok=True):
        result = subprocess.run([binary, "inspect", str(path)], capture_output=True, text=True)
        assert (result.returncode == 0) == ok, (result.stdout, result.stderr)
        if not ok:
            assert not result.stdout and result.stderr.startswith("genblock: "), result
            return result.stderr
        assert not result.stderr, result.stderr
        return json.loads(result.stdout)

    def create(*args):
        subprocess.run([binary, "create", *map(str, args)], check=True, capture_output=True)

    with tempfile.TemporaryDirectory(prefix="genblock-inspect-") as directory:
        root = pathlib.Path(directory)
        volume = root / "volume"
        identity = "b4466885-5a14-5f80-baad-181bdaea2b43"
        seed = 18446744073709551615
        create(volume, 1048576, "--directory", "--seed", seed, "--id", identity)
        expected = {
            "format_version": 2, "volume_id": identity, "seed": seed,
            "block_size": 4096, "block_count": 256, "size_bytes": 1048576,
            "generator": "splitmix64-v1",
        }
        result = inspect(volume)
        assert result.pop("attached") in (False, None)
        assert result == expected, result
        assert inspect(volume) == inspect(volume / "volume.conf")
        runtime = volume / ".genblock-runtime"
        runtime.write_text("corrupt runtime\n")
        for arguments, expected_error in (
            (("recover", "--volume", str(volume)), "corrupt recovery runtime record"),
            (("start", str(volume)), "recovery runtime record already exists"),
        ):
            refused = subprocess.run([binary, *arguments], capture_output=True, text=True)
            assert refused.returncode != 0
            assert expected_error in refused.stderr or "built without libublksrv" in refused.stderr, refused.stderr
        assert runtime.read_text() == "corrupt runtime\n"
        runtime.unlink()
        runtime.symlink_to(root / "absent")
        refused = subprocess.run([binary, "start", str(volume)], capture_output=True, text=True)
        assert refused.returncode != 0
        assert "runtime record already exists" in refused.stderr or "built without libublksrv" in refused.stderr
        assert runtime.is_symlink()
        runtime.unlink()
        for name in ("volume.conf", "data", "map"):
            (volume / name).chmod(0o400)
        # Inspection must not need Engine's write permissions or exclusive lock.
        with (volume / "volume.conf").open("rb") as config:
            fcntl.flock(config, fcntl.LOCK_EX | fcntl.LOCK_NB)
            assert inspect(volume)["volume_id"] == identity
        legacy = root / "legacy"
        legacy.mkdir()
        create(legacy / "volume.conf", 1049000, "--block-size", 1024, "--seed", seed)
        refused = subprocess.run([binary, "start", str(legacy), "--recoverable"],
                                 capture_output=True, text=True)
        assert refused.returncode != 0
        assert "genblock 2 volume directory" in refused.stderr or "built without libublksrv" in refused.stderr
        old = inspect(legacy)
        assert old.pop("attached") in (False, None)
        assert old == dict(expected, format_version=1, volume_id=None,
                           block_size=1024, block_count=1024)
        assert inspect(legacy) == inspect(legacy / "volume.conf")
        assert "missing" in inspect(root / "missing", ok=False)
        corrupt = root / "corrupt"
        corrupt.mkdir()
        (corrupt / "volume.conf").write_text("not a genblock config\n")
        assert "config" in inspect(corrupt, ok=False)
        (volume / "data").chmod(0o600)
        with (volume / "data").open("r+b") as data:
            data.truncate(4096)
        assert "size" in inspect(volume, ok=False)
        invalid = subprocess.run([binary, "inspect", str(legacy), "extra"], capture_output=True)
        assert invalid.returncode != 0 and not invalid.stdout
    print("PASS inspect v1/v2 JSON schema, exact uint64 seed, read-only locked files, and invalid volumes")


def directory_tests(binary, crash_driver):
    def run(*args, ok=True, cwd=None):
        result = subprocess.run([binary, *map(str, args)], capture_output=True, text=True, cwd=cwd)
        assert (result.returncode == 0) == ok, (args, result.stdout, result.stderr)
        return result.stdout

    def crash(operation, volume, point):
        result = subprocess.run([crash_driver, operation, str(volume), point],
                                capture_output=True, text=True)
        assert result.returncode == 86, (point, result.stdout, result.stderr)

    with tempfile.TemporaryDirectory(prefix="genblock-directory-cli-") as directory:
        root = pathlib.Path(directory)
        volume = root / "volume"
        identity = "b4466885-5a14-5f80-baad-181bdaea2b43"
        run("create", volume, 1048576, "--directory", "--seed", 42, "--id", identity)
        text = (volume / "volume.conf").read_text()
        assert text.startswith("genblock 2\ngenerator splitmix64-v1\nvolume_id " + identity + "\n")
        assert 'data "data"\nmap "map"\n' in text and str(root) not in text
        assert "seed 42" in run("info", volume)
        run("read", volume, 0, root / "generated")
        payload = root / "payload"
        payload.write_bytes(b"W" * 4096)
        run("write", volume, 3, payload)
        run("dictionary-add", volume, payload, ok=False)
        (volume / "escape").symlink_to(payload)
        run("dictionary-add", volume, volume / "escape", ok=False)
        (volume / "escape").unlink()
        assert (volume / "volume.conf").read_text() == text
        (volume / "volume.conf").write_text(text + 'dictionary 1 "../payload"\n')
        run("info", volume, ok=False)
        (volume / "volume.conf").write_text(text)
        for bad_text in (
            text.replace(identity, "not-a-uuid"),
            text.replace("genblock 2", "genblock 3"),
            text.replace('data "data"', 'data "../payload"'),
        ):
            (volume / "volume.conf").write_text(bad_text)
            run("info", volume, ok=False)
        (volume / "volume.conf").write_text(text)
        run("create", volume, 1048576, "--directory", "--id", identity, ok=False)
        assert (volume / "volume.conf").read_text() == text
        moved = root / "moved"
        volume.rename(moved)
        assert identity in run("info", moved, cwd="/")
        run("read", moved, 0, root / "generated-moved", cwd="/")
        run("read", moved, 3, root / "written-moved", cwd="/")
        assert (root / "generated").read_bytes() == (root / "generated-moved").read_bytes()
        assert (root / "written-moved").read_bytes() == payload.read_bytes()
        run("delete", moved)
        assert not moved.exists()
        random_volume = root / "random"
        run("create", random_volume, 1048576, "--directory")
        random_id = next(line.split()[1] for line in run("info", random_volume).splitlines()
                         if line.startswith("volume_id "))
        assert uuid.UUID(random_id).version == 4
        run("delete", random_volume)
        for bad in ("", "not-a-uuid", identity[:-1], identity[:-1] + "z", identity.replace("-", "")):
            run("create", root / "bad", 4096, "--directory", "--id", bad, ok=False)
            assert not (root / "bad").exists()
        run("create", root / "legacy", 4096, "--id", identity, ok=False)
        run("create", root / "bad", 4096, "--directory", "--data", payload, ok=False)
        for name in ("occupied-file", "occupied-dir"):
            target = root / name
            if name.endswith("file"):
                target.write_bytes(b"untouched")
            else:
                target.mkdir()
            run("create", target, 4096, "--directory", ok=False)
            assert target.read_bytes() == b"untouched" if target.is_file() else not list(target.iterdir())

    create_points = (
        "create.mkdir", "create.config-open", "create.data-open", "create.map-open",
        "create.data-size", "create.map-size", "create.data-sync", "create.map-sync",
        "create.config-write", "create.config-sync", "create.directory-sync",
        "create.rename", "create.parent-sync",
    )
    delete_points = (
        "delete.rename", "delete.parent-sync", "delete.unlink.data", "delete.unlink.map",
        "delete.unlink.dictionaries/source", "delete.subdirectory", "delete.contents-sync",
        "delete.config", "delete.directory-sync", "delete.rmdir", "delete.final-parent-sync",
    )
    for point in create_points:
        with tempfile.TemporaryDirectory(prefix="genblock-create-crash-") as directory:
            root = pathlib.Path(directory)
            volume = root / "volume"
            crash("create", volume, point)
            published = point in ("create.rename", "create.parent-sync")
            assert volume.exists() == published, point
            if published:
                assert "seed 42" in run("info", volume)
            run("sweep", root)
            assert list(root.iterdir()) == ([volume] if published else []), point
            if published:
                run("delete", volume)
    for point in delete_points:
        with tempfile.TemporaryDirectory(prefix="genblock-delete-crash-") as directory:
            root = pathlib.Path(directory)
            volume = root / "volume"
            run("create", volume, 1048576, "--directory")
            (volume / "dictionaries").mkdir()
            source = volume / "dictionaries" / "source"
            source.write_bytes(b"D" * 4096)
            run("dictionary-add", volume, source)
            crash("delete", volume, point)
            assert not volume.exists(), point
            run("sweep", root)
            assert not list(root.iterdir()), point

    for operation, point in (("create", "create.mkdir"), ("delete", "delete.parent-sync")):
        with tempfile.TemporaryDirectory(prefix="genblock-sweep-lock-") as directory:
            root = pathlib.Path(directory)
            volume = root / "volume"
            if operation == "delete":
                run("create", volume, 1048576, "--directory")
            crash(operation, volume, point)
            pending, = root.iterdir()
            fd = os.open(pending, os.O_RDONLY | os.O_DIRECTORY)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                assert "in progress" in run("sweep", root)
                assert pending.is_dir()
            finally:
                os.close(fd)
            assert "removed" in run("sweep", root) and not pending.exists()

    with tempfile.TemporaryDirectory(prefix="genblock-partial-config-") as directory:
        root = pathlib.Path(directory)
        volume = root / "volume"
        run("create", volume, 1048576, "--directory")
        text = (volume / "volume.conf").read_bytes()
        identity = next(line.split()[1] for line in text.decode().splitlines()
                        if line.startswith("volume_id "))
        for length in (4, text.index(b"block_size") - 5, text.index(b"seed") + 6, len(text) - 3):
            pending = root / ("partial.tmp-" + identity)
            pending.mkdir(mode=0o700)
            (pending / "volume.conf").write_bytes(text[:length])
            assert "removed" in run("sweep", root) and not pending.exists()
        run("delete", volume)

    with tempfile.TemporaryDirectory(prefix="genblock-sweep-unknown-") as directory:
        root = pathlib.Path(directory)
        foreign = root / ("foreign.tmp-" + str(uuid.uuid4()))
        foreign.mkdir(mode=0o700)
        (foreign / "important").write_bytes(b"preserve")
        malformed = root / "foreign.deleting-not-a-uuid"
        malformed.mkdir()
        unknown_config = root / ("unknown.tmp-" + str(uuid.uuid4()))
        unknown_config.mkdir(mode=0o700)
        (unknown_config / "volume.conf").write_bytes(b"not a genblock creation")
        (root / ("link.tmp-" + str(uuid.uuid4()))).symlink_to(foreign, target_is_directory=True)
        assert "kept" in run("sweep", root)
        assert (foreign / "important").read_bytes() == b"preserve" and malformed.is_dir()
        assert (unknown_config / "volume.conf").read_bytes() == b"not a genblock creation"
    print("PASS directory CLI, 24 create/delete crash boundaries, locked sweep, and unknown-entry preservation")


def main():
    binary = str(pathlib.Path(sys.argv[1]).resolve())
    with tempfile.TemporaryDirectory(prefix="genblock-cli-") as directory:
        root = pathlib.Path(directory)
        config = root / "disk.conf"

        def run(*args, ok=True):
            result = subprocess.run([binary, *map(str, args)], capture_output=True, text=True)
            assert (result.returncode == 0) == ok, (args, result.stdout, result.stderr)
            return result.stdout

        run("--help")
        run("create", config, 1049000, "--block-size", 4096, "--seed", 42)
        assert "capacity 1048576" in run("info", config)
        run("create", config, 1048576, ok=False)
        run("read", config, 10, root / "generated")
        run("read", config, 10, root / "generated-again")
        generated = (root / "generated").read_bytes()
        assert generated == (root / "generated-again").read_bytes()
        payload = root / "payload"
        payload.write_bytes(b"W" * 4096)
        run("write", config, 10, payload)
        run("read", config, 10, root / "written")
        assert (root / "written").read_bytes() == payload.read_bytes()
        run("read", config, 10, payload, ok=False)
        assert payload.read_bytes() == b"W" * 4096
        run("assign", config, 10, 1, "generated")
        run("read", config, 10, root / "discarded")
        assert (root / "discarded").read_bytes() == generated
        run("assign", config, 10, 1, "zero")
        run("read", config, 10, root / "zero")
        assert (root / "zero").read_bytes() == bytes(4096)
        assert "dictionary 0" in run("dictionary-add", config, payload)
        assert "dictionary 0" in run("info", config)
        run("assign", config, 10, 5, "dictionary", 0)
        run("read", config, 14, root / "dictionary")
        assert (root / "dictionary").read_bytes() == payload.read_bytes()
        for args in [
            ("assign", config, 0, 1, "dictionary", 248),
            ("assign", config, 256, 1, "zero"),
            ("assign", config, "-1", 1, "zero"),
            ("write", config, 0, root / "zero-missing"),
            ("info", config, "extra"),
            ("stop", "-1"),
        ]:
            run(*args, ok=False)
        short_input = root / "short"
        short_input.write_bytes(b"short")
        run("write", config, 0, short_input, ok=False)
        # Paths are persistent and absolute: reopening is independent of cwd.
        result = subprocess.run([binary, "info", str(config)], cwd="/", capture_output=True)
        assert result.returncode == 0, result.stderr
        search_only = root / "search-only"
        search_only.mkdir()
        legacy = search_only / "legacy.conf"
        run("create", legacy, 4096, "--seed", 42)
        search_only.chmod(0o111)
        try:
            assert "seed 42" in run("info", legacy)
            run("read", legacy, 0, root / "search-only-read")
            assert len((root / "search-only-read").read_bytes()) == 4096
        finally:
            search_only.chmod(0o700)
        if not pathlib.Path("/dev/ublk-control").exists():
            run("start", config, ok=False)
            run("stop", 0, ok=False)
            run("info", config)  # Failed startup released its definition locks.
    print("PASS CLI lifecycle, range validation, dictionaries, and restart")
    inspect_tests(binary)
    directory_tests(binary, str(pathlib.Path(sys.argv[2]).resolve()))


if __name__ == "__main__":
    main()
