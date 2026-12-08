"""Disposable single-node k3s block test; --seam deliberately restarts the plugin."""

import argparse
import json
import os
import pathlib
import re
import subprocess
import time
import uuid


def kubectl(*args, value=None, check=True):
    result = subprocess.run(["k3s", "kubectl", *args],
                            input=None if value is None else json.dumps(value),
                            text=True, capture_output=True, timeout=210, check=False)
    if check and result.returncode:
        raise RuntimeError(result.stderr)
    return result.stdout.strip()


def wait(predicate, description, timeout=180):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(1)
    raise TimeoutError(description)


def devices():
    return sorted(p.name for p in pathlib.Path("/sys/block").glob("ublkb*"))


def controls():
    return sorted(p.name for p in pathlib.Path("/sys/class/ublk-char").glob("ublkc*"))


def processes():
    result = []
    for process in pathlib.Path("/proc").iterdir():
        if not process.name.isdecimal():
            continue
        try:
            if (process / "comm").read_text().strip() == "genblock":
                stat = (process / "stat").read_text().rsplit(")", 1)[1].split()
                if stat[0] != "Z":
                    result.append(int(process.name))
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            pass
    return sorted(result)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--seam", action="store_true")
    parser.add_argument("--access-mode", choices=["ReadWriteOnce", "ReadWriteOncePod"],
                        default="ReadWriteOncePod")
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error("requires root on the single-node lab")
    namespace = "genblock-e2e-" + uuid.uuid4().hex[:8]
    before_devices, before_processes = devices(), processes()
    before_controls = controls()
    if args.seam and (before_devices or before_processes):
        raise RuntimeError("restart seam requires an idle node with no existing ublk devices/backends")
    volume = None
    kubectl("create", "namespace", namespace)
    try:
        pvc = {"apiVersion": "v1", "kind": "PersistentVolumeClaim",
               "metadata": {"name": "block", "namespace": namespace},
               "spec": {"accessModes": [args.access_mode], "volumeMode": "Block",
                        "storageClassName": "genblock",
                        "resources": {"requests": {"storage": "4Pi"}}}}
        pod = {"apiVersion": "v1", "kind": "Pod",
               "metadata": {"name": "blockcheck", "namespace": namespace},
               "spec": {"restartPolicy": "Never", "terminationGracePeriodSeconds": 10,
                        "containers": [{"name": "check", "image": "genblock-blockcheck:dev",
                                        "imagePullPolicy": "Never",
                                        "args": ["--hold"] if args.seam else [],
                                        "volumeDevices": [{"name": "data", "devicePath": "/dev/genblock"}]}],
                        "volumes": [{"name": "data", "persistentVolumeClaim": {"claimName": "block"}}]}}
        kubectl("apply", "-f", "-", value={"apiVersion": "v1", "kind": "List", "items": [pvc, pod]})
        wait(lambda: "PASS deterministic" in kubectl("logs", "-n", namespace, "blockcheck", check=False),
             "block pod did not pass direct-I/O checks", timeout=240)
        pv = kubectl("get", "pvc", "block", "-n", namespace, "-o", "jsonpath={.spec.volumeName}")
        volume = kubectl("get", "pv", pv, "-o", "jsonpath={.spec.csi.volumeHandle}")
        if not re.fullmatch(r"[0-9a-f-]{36}", volume):
            raise RuntimeError("unexpected volume handle")
        root = pathlib.Path("/var/lib/genblock-backing")
        if not (root / "volumes" / volume).is_dir():
            raise RuntimeError("volume directory absent")
        print(kubectl("logs", "-n", namespace, "blockcheck"))
        if args.seam:
            before = {"devices": devices(), "controls": controls(), "processes": len(processes())}
            plugin = kubectl("get", "pods", "-n", "genblock-system", "-l", "app=genblock-node",
                             "-o", "jsonpath={.items[0].metadata.name}")
            kubectl("delete", "pod", plugin, "-n", "genblock-system", "--wait=true", "--timeout=90s")
            kubectl("rollout", "status", "daemonset/genblock-node", "-n", "genblock-system", "--timeout=180s")
            time.sleep(5)
            phase = kubectl("get", "pod", "blockcheck", "-n", namespace, "-o", "jsonpath={.status.phase}")
            logs = kubectl("logs", "-n", namespace, "blockcheck")
            print("SEAM", json.dumps({"before": before, "after": {
                "devices": devices(), "controls": controls(), "processes": len(processes()), "pod_phase": phase},
                "io_tail": logs.splitlines()[-5:]}))
        else:
            wait(lambda: kubectl("get", "pod", "blockcheck", "-n", namespace,
                                 "-o", "jsonpath={.status.phase}") == "Succeeded", "block pod did not exit successfully")
        kubectl("delete", "pod", "blockcheck", "-n", namespace, "--wait=true", "--timeout=120s")
        kubectl("delete", "pvc", "block", "-n", namespace, "--wait=true", "--timeout=120s")
        wait(lambda: not (root / "volumes" / volume).exists() and
             not (root / ".csi-state" / (volume + ".json")).exists(), "volume/state cleanup failed")
        wait(lambda: devices() == before_devices and processes() == before_processes,
             "device/process inventory did not return to baseline")
        if args.seam:
            print("SEAM control allocations remaining above baseline:", sorted(set(controls()) - set(before_controls)))
        else:
            wait(lambda: controls() == before_controls, "kernel control allocations did not return to baseline")
        print("PASS cleanup: volume directory and state gone; block devices/processes match baseline")
    finally:
        kubectl("delete", "namespace", namespace, "--wait=true", "--timeout=180s")


if __name__ == "__main__":
    main()
