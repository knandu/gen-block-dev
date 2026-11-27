"""Nonprivileged CLI lifecycle and persistent definition checks."""

import pathlib
import subprocess
import sys
import tempfile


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
        if not pathlib.Path("/dev/ublk-control").exists():
            run("start", config, ok=False)
            run("stop", 0, ok=False)
            run("info", config)  # Failed startup released its definition locks.
    print("PASS CLI lifecycle, range validation, dictionaries, and restart")


if __name__ == "__main__":
    main()
