"""Run pinned csi-sanity against a standalone root driver on the mounted backing FS."""

import argparse
import os
import pathlib
import subprocess
import tempfile
import time


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--driver", type=pathlib.Path, required=True)
    parser.add_argument("--genblock", type=pathlib.Path, required=True)
    parser.add_argument("--runner", type=pathlib.Path, required=True)
    parser.add_argument("--logs", type=pathlib.Path, required=True)
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error("requires root on a disposable Linux lab VM")
    args.logs.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="genblock-csi-sanity-") as directory:
        root = pathlib.Path(directory)
        endpoint = "unix://" + str(root / "csi.sock")
        with (args.logs / "driver.log").open("w") as log:
            process = subprocess.Popen([
                str(args.driver.resolve()), "--endpoint=" + endpoint,
                "--genblock=" + str(args.genblock.resolve()), "--node-id=sanity-node",
            ], stdout=log, stderr=log, stdin=subprocess.DEVNULL)
            try:
                for _ in range(200):
                    if (root / "csi.sock").exists():
                        break
                    if process.poll() is not None:
                        raise RuntimeError("driver exited; see driver.log")
                    time.sleep(.1)
                else:
                    raise TimeoutError("CSI socket did not appear")
                with (args.logs / "sanity.log").open("w") as output:
                    result = subprocess.run([
                        str(args.runner.resolve()), "--csi.endpoint=" + endpoint,
                        "--csi.testvolumeaccesstype=block", "--csi.testvolumesize=1048576",
                        "--csi.mountdir=" + str(root / "mount"),
                        "--csi.stagingdir=" + str(root / "stage"), "--ginkgo.v", "--ginkgo.no-color",
                    ], stdout=output, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, timeout=600)
            finally:
                process.terminate()
                process.wait(timeout=30)
    print((args.logs / "sanity.log").read_text()[-2500:])
    raise SystemExit(result.returncode)


if __name__ == "__main__":
    main()
