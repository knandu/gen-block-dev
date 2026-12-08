"""Opt-in idle-lab test of a plugin started before the backing disk is mounted."""

import argparse
import json
import os
import pathlib
import subprocess
import time
import uuid

from e2e import controls, devices, kubectl, processes, wait


ROOT = pathlib.Path("/var/lib/genblock-backing")


def selector(value):
    kubectl("patch", "daemonset", "genblock-node", "-n", "genblock-system",
            "--type=json", "-p", json.dumps([{
                "op": "replace", "path": "/spec/template/spec/nodeSelector", "value": value,
            }]))


def pods():
    return json.loads(kubectl("get", "pods", "-n", "genblock-system",
                              "-l", "app=genblock-node", "-o", "json"))["items"]


def plugin():
    items = pods()
    if len(items) != 1:
        return None
    pod = items[0]
    for container in pod.get("status", {}).get("containerStatuses", []):
        if container["name"] == "plugin" and "running" in container["state"]:
            return pod["metadata"]["name"], container["containerID"], container["restartCount"]
    return None


def mounted():
    return subprocess.run(["mountpoint", "-q", str(ROOT)], check=False).returncode == 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run", action="store_true", help="authorize the bounded unmount/remount")
    args = parser.parse_args()
    if not args.run or os.geteuid() != 0:
        parser.error("--run and root on the idle disposable lab are required")
    if devices() or processes():
        raise RuntimeError("active ublk devices/backends; refusing unmount")
    all_pods = json.loads(kubectl("get", "pods", "-A", "-o", "json"))["items"]
    if any("persistentVolumeClaim" in volume
           for pod in all_pods for volume in pod["spec"].get("volumes", [])):
        raise RuntimeError("PVC consumers exist; refusing unmount")
    if len(json.loads(kubectl("get", "nodes", "-o", "json"))["items"]) != 1:
        raise RuntimeError("this test is restricted to the single-node lab")
    filesystem = json.loads(subprocess.check_output(
        ["findmnt", "--json", "--mountpoint", str(ROOT), "-o", "FSTYPE,UUID"], text=True))["filesystems"][0]
    if filesystem["fstype"] != "xfs" or not filesystem["uuid"]:
        raise RuntimeError("expected an existing UUID-mounted XFS filesystem")
    if list((ROOT / "volumes").iterdir()) or list((ROOT / ".csi-state").iterdir()):
        raise RuntimeError("backing volumes/state must be empty")
    fstab = pathlib.Path("/etc/fstab").read_text().splitlines()
    if not any(line.split()[:2] == ["UUID=" + filesystem["uuid"], str(ROOT)] for line in fstab):
        raise RuntimeError("the existing fstab must identify this exact XFS mount")
    daemonset = json.loads(kubectl("get", "daemonset", "genblock-node",
                                   "-n", "genblock-system", "-o", "json"))
    original = daemonset["spec"]["template"]["spec"]["nodeSelector"]
    namespace = "genblock-mount-" + uuid.uuid4().hex[:8]
    underlying = None
    namespace_created = False
    before_controls = controls()
    try:
        selector(dict(original, **{"genblock.csi.kirubanandan.me/mount-test": "disabled"}))
        wait(lambda: not pods(), "plugin pods did not stop")
        subprocess.run(["umount", str(ROOT)], check=True)
        underlying = os.open(ROOT, os.O_RDONLY | os.O_DIRECTORY)
        original_entries = sorted(os.listdir(underlying))
        selector(original)
        wait(lambda: plugin() is not None, "plugin did not start while unmounted", timeout=90)
        before = plugin()
        time.sleep(2)
        if sorted(os.listdir(underlying)) != original_entries:
            raise RuntimeError("plugin created files on the underlying OS filesystem")
        print("PASS plugin running while unmounted; no backing files created")
        subprocess.run(["mount", str(ROOT)], check=True)
        kubectl("rollout", "status", "daemonset/genblock-node", "-n", "genblock-system", "--timeout=180s")
        if plugin() != before:
            raise RuntimeError("plugin container restarted instead of receiving the propagated mount")
        kubectl("create", "namespace", namespace)
        namespace_created = True
        pvc = {"apiVersion": "v1", "kind": "PersistentVolumeClaim",
               "metadata": {"name": "block", "namespace": namespace},
               "spec": {"accessModes": ["ReadWriteOncePod"], "volumeMode": "Block", "storageClassName": "genblock",
                        "resources": {"requests": {"storage": "4Pi"}}}}
        pod = {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": "check", "namespace": namespace},
               "spec": {"restartPolicy": "Never", "terminationGracePeriodSeconds": 10,
                        "containers": [{"name": "check", "image": "genblock-blockcheck:dev", "imagePullPolicy": "Never",
                                        "args": ["--hold"],
                                        "volumeDevices": [{"name": "data", "devicePath": "/dev/genblock"}]}],
                        "volumes": [{"name": "data", "persistentVolumeClaim": {"claimName": "block"}}]}}
        kubectl("apply", "-f", "-", value={"apiVersion": "v1", "kind": "List", "items": [pvc, pod]})
        wait(lambda: "PASS deterministic" in kubectl("logs", "-n", namespace, "check", check=False),
             "post-remount block I/O did not pass", timeout=240)
        pv = kubectl("get", "pvc", "block", "-n", namespace, "-o", "jsonpath={.spec.volumeName}")
        handle = kubectl("get", "pv", pv, "-o", "jsonpath={.spec.csi.volumeHandle}")
        uuid.UUID(handle)
        disk = pathlib.Path("/dev/disk/by-uuid") / filesystem["uuid"]
        disk_device = disk.stat().st_rdev
        for path in [ROOT / "volumes" / handle / name for name in ("volume.conf", "data", "map")]:
            if path.stat().st_dev != disk_device:
                raise RuntimeError("volume file did not land on the XFS disk")
        if (ROOT / ".csi-state" / (handle + ".json")).stat().st_dev != disk_device:
            raise RuntimeError("state file did not land on XFS")
        if sorted(os.listdir(underlying)) != original_entries:
            raise RuntimeError("files leaked onto the underlying OS filesystem")
        print("PASS same plugin container; config/data/map/state st_dev matches UUID-selected XFS disk")
        print(kubectl("logs", "-n", namespace, "check", "--tail=4"))
    finally:
        if not mounted():
            subprocess.run(["mount", str(ROOT)], check=True)
        selector(original)
        if namespace_created:
            kubectl("delete", "namespace", namespace, "--wait=true", "--timeout=180s")
        if underlying is not None:
            os.close(underlying)
        kubectl("rollout", "status", "daemonset/genblock-node", "-n", "genblock-system", "--timeout=180s")
    wait(lambda: not devices() and not processes() and not list((ROOT / "volumes").iterdir()) and
         not list((ROOT / ".csi-state").iterdir()) and controls() == before_controls,
         "test resources were not cleaned")
    restored = subprocess.check_output(["findmnt", "-n", "--mountpoint", str(ROOT), "-o", "UUID"], text=True).strip()
    if restored != filesystem["uuid"]:
        raise RuntimeError("backing mount UUID changed")
    print("PASS original XFS mount and DaemonSet restored; no block devices/backends/volumes/state; control allocations match baseline")


if __name__ == "__main__":
    main()
