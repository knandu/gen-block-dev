"""Opt-in single-node recovery test; owns its PVCs, pods and fault-injection image."""

import argparse
import json
import os
import pathlib
import signal
import subprocess
import sys
import time
import uuid

from e2e import controls, devices, kubectl, processes, wait

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "scripts"))
from image import build

BACKING = pathlib.Path("/var/lib/genblock-backing")
MARKER = BACKING / ".test-block-recovery"
SYSTEM = "genblock-system"
TEST_IMAGE = "genblock-csi-recovery-test:dev"


def command(*args):
    return subprocess.check_output(list(map(str, args)), text=True, timeout=180)


def plugin():
    pods = json.loads(kubectl("get", "pods", "-n", SYSTEM, "-l", "app=genblock-node", "-o", "json"))["items"]
    if len(pods) != 1:
        raise RuntimeError("expected exactly one plugin pod")
    return pods[0]


def patch(image, args):
    kubectl("patch", "daemonset", "genblock-node", "-n", SYSTEM, "--type=json", "-p", json.dumps([
        {"op": "replace", "path": "/spec/template/spec/containers/0/image", "value": image},
        {"op": "replace", "path": "/spec/template/spec/containers/0/args", "value": args},
    ]))
    kubectl("rollout", "status", "daemonset/genblock-node", "-n", SYSTEM, "--timeout=180s")


def remove_plugin(grace=15):
    pod = plugin()
    kubectl("delete", "pod", pod["metadata"]["name"], "-n", SYSTEM,
            "--grace-period=" + str(grace), "--wait=true", "--timeout=90s")
    kubectl("rollout", "status", "daemonset/genblock-node", "-n", SYSTEM, "--timeout=180s")
    if plugin()["metadata"]["uid"] == pod["metadata"]["uid"]:
        raise AssertionError("plugin pod was not replaced")


def create_pvc(namespace, name, selected_node=None):
    metadata = {"name": name, "namespace": namespace}
    if selected_node:
        metadata["annotations"] = {"volume.kubernetes.io/selected-node": selected_node}
    kubectl("apply", "-f", "-", value={
        "apiVersion": "v1", "kind": "PersistentVolumeClaim", "metadata": metadata,
        "spec": {"accessModes": ["ReadWriteOnce"], "volumeMode": "Block", "storageClassName": "genblock",
                 "resources": {"requests": {"storage": "1Gi"}}},
    })


def create_pod(namespace, name, claim, workload=False):
    kubectl("apply", "-f", "-", value={
        "apiVersion": "v1", "kind": "Pod", "metadata": {"name": name, "namespace": namespace},
        "spec": {"restartPolicy": "Never", "terminationGracePeriodSeconds": 5,
                 "containers": [{"name": "check", "image": "genblock-blockcheck:dev", "imagePullPolicy": "Never",
                                 "args": ["--recovery-workload"] if workload else ["--help"],
                                 "volumeDevices": [{"name": "data", "devicePath": "/dev/genblock"}]}],
                 "volumes": [{"name": "data", "persistentVolumeClaim": {"claimName": claim}}]},
    })


def state_path(namespace, claim="block"):
    pv = kubectl("get", "pvc", claim, "-n", namespace, "-o", "jsonpath={.spec.volumeName}")
    handle = kubectl("get", "pv", pv, "-o", "jsonpath={.spec.csi.volumeHandle}")
    uuid.UUID(handle)
    return BACKING / ".csi-state" / (handle + ".json")


def rpc(namespace, operation="status"):
    text = kubectl("exec", "-n", namespace, "workload", "--", "/blockcheck",
                   "--workload-command=" + operation)
    result = json.loads(text)
    assert result["Bad"] == 0, result
    return result


def eventually_status(namespace, test, description):
    result = None

    def ready():
        nonlocal result
        result = rpc(namespace)
        return test(result)
    wait(ready, description)
    return result


def backend_pid(path):
    volume = str(BACKING / "volumes" / json.loads(path.read_text())["volume_id"])
    matches = []
    for process in pathlib.Path("/proc").iterdir():
        if not process.name.isdecimal():
            continue
        try:
            args = (process / "cmdline").read_bytes().split(b"\0")
            if volume.encode() in args and (b"start" in args or b"recover" in args):
                matches.append(int(process.name))
        except (FileNotFoundError, ProcessLookupError, PermissionError):
            pass
    if len(matches) != 1:
        raise RuntimeError("cannot prove unique backend ownership: " + str(matches))
    return matches[0]


def crash_backend(path):
    pid = backend_pid(path)
    print("confirmed owned backend crash", {"device": json.loads(path.read_text())["device"], "pid": pid}, flush=True)
    os.kill(pid, signal.SIGKILL)
    return pid


def backend_changed(path, previous):
    try:
        return backend_pid(path) != previous
    except RuntimeError:
        return False


def started(namespace):
    wait(lambda: kubectl("get", "pod", "workload", "-n", namespace,
                         "-o", "jsonpath={.status.phase}") == "Running", "workload did not run")
    return eventually_status(namespace, lambda v: v["Acknowledged"] >= 10, "workload did not write")


def cleanup_claim(namespace, claim, pod, path):
    volume = BACKING / "volumes" / path.stem
    kubectl("delete", "pod", pod, "-n", namespace, "--wait=true", "--timeout=120s")
    kubectl("delete", "pvc", claim, "-n", namespace, "--wait=true", "--timeout=120s")
    wait(lambda: not path.exists() and not volume.exists(), "unstage/delete left state or volume")


def prepare_image(args):
    files = {"/usr/local/bin/genblock-csi": args.driver,
             "/usr/local/bin/genblock": args.proxy,
             "/usr/local/libexec/genblock": args.genblock}
    dependencies = command("ldd", args.genblock)
    if "not found" in dependencies:
        raise RuntimeError(dependencies)
    for line in dependencies.splitlines():
        fields = line.strip().split()
        path = fields[fields.index("=>") + 1] if "=>" in fields else fields[0]
        if path.startswith("/"):
            files[path] = pathlib.Path(path)
    archive = args.logs / "recovery-test.oci.tar"
    build(archive, TEST_IMAGE, files, "/usr/local/bin/genblock-csi")
    print(command("k3s", "ctr", "images", "import", archive), flush=True)


def inflight_calls(namespace, path, logs):
    node = plugin()["spec"]["nodeName"]
    create_pvc(namespace, "inflight-stage", node)
    wait(lambda: kubectl("get", "pvc", "inflight-stage", "-n", namespace,
                         "-o", "jsonpath={.status.phase}") == "Bound", "pre-provisioned PVC did not bind")
    pod = plugin()
    container = next(c for c in pod["status"]["containerStatuses"] if c["name"] == "plugin")
    identity = container["containerID"].removeprefix("containerd://")
    info = json.loads(command("k3s", "crictl", "inspect", identity))
    pid = info["info"]["pid"]
    args = pathlib.Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0")
    if b"/usr/local/bin/genblock-csi" not in args:
        raise RuntimeError("refusing to pause an unverified plugin process")
    since = str(time.time())
    os.kill(pid, signal.SIGSTOP)
    try:
        create_pod(namespace, "inflight-stage", "inflight-stage")
        create_pod(namespace, "inflight-publish", "block")
        time.sleep(8)
        remove_plugin(grace=5)
    finally:
        # If deletion failed, do not leave the exact paused process frozen.
        if pathlib.Path(f"/proc/{pid}/cmdline").exists():
            try:
                if pathlib.Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0") == args:
                    os.kill(pid, signal.SIGCONT)
            except ProcessLookupError:
                pass
    for name in ("inflight-stage", "inflight-publish"):
        wait(lambda: kubectl("get", "pod", name, "-n", namespace,
                             "-o", "jsonpath={.status.phase}") == "Succeeded",
             "kubelet did not retry " + name)
    log = command("journalctl", "-u", "k3s", "--since=@" + since, "--no-pager", "-o", "cat")
    (logs / "kubelet-inflight.log").write_text(log)
    print("PASS kubelet: previously pending stage/publish consumers eventually Succeeded after plugin replacement",
          flush=True)
    kubectl("delete", "pod", "inflight-publish", "-n", namespace, "--wait=true", "--timeout=120s")
    other = state_path(namespace, "inflight-stage")
    cleanup_claim(namespace, "inflight-stage", "inflight-stage", other)
    rpc(namespace, "verify")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("driver", "genblock", "proxy", "probe", "logs"):
        parser.add_argument("--" + name, type=pathlib.Path, required=True)
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error("requires root on the idle single-node lab")
    if devices() or processes() or controls() or MARKER.exists():
        raise RuntimeError("requires an idle node; refusing shared devices or existing test marker")
    if len(json.loads(kubectl("get", "nodes", "-o", "json"))["items"]) != 1:
        raise RuntimeError("single-node lab only")
    if list((BACKING / "volumes").iterdir()) or list((BACKING / ".csi-state").iterdir()):
        raise RuntimeError("requires empty backing volumes/state")
    args.logs.mkdir(parents=True, exist_ok=True)
    original = json.loads(kubectl("get", "daemonset", "genblock-node", "-n", SYSTEM, "-o", "json"))
    container = original["spec"]["template"]["spec"]["containers"][0]
    original_image, original_args = container["image"], container.get("args", [])
    namespace = "genblock-recovery-" + uuid.uuid4().hex[:8]
    prepare_image(args)
    kubectl("create", "namespace", namespace)
    summary = {}
    try:
        patch(TEST_IMAGE, original_args)
        create_pvc(namespace, "block")
        create_pod(namespace, "workload", "block", True)
        started(namespace)
        path = state_path(namespace)
        device = json.loads(path.read_text())["device"]
        loops = []
        for iteration in range(20):
            before = rpc(namespace)
            began = time.time_ns()
            remove_plugin()
            after = eventually_status(namespace, lambda v: v["Acknowledged"] > before["Acknowledged"],
                                      "I/O did not resume after plugin deletion")
            checked = rpc(namespace, "verify")
            assert json.loads(path.read_text())["device"] == device
            info = json.loads(command(args.probe, device.removeprefix("/dev/ublkb")))
            assert info["state"] == 1 and info["flags"] & 24 == 24 and info["sectors"] == 2097152, info
            assert len(devices()) == len(controls()) == len(processes()) == 1
            assert after["LastPauseCompletedNS"] > began, after
            outage = (after["LastPauseCompletedNS"] - began) / 1e9
            loops.append(outage)
            print("PASS pod cycle", iteration + 1, json.dumps({
                "observed_resume_seconds": outage, "io_pause_ms": after["LastPauseMS"],
                "max_io_latency_ms": after["MaxLatencyMS"],
                "acknowledged": checked["Acknowledged"], "verified": checked["Verified"]}), flush=True)
        summary["pod_cycles"] = {"completed": len(loops), "maximum_observed_resume_seconds": max(loops),
                                  "workload": rpc(namespace, "verify")}
        old = crash_backend(path)
        wait(lambda: backend_changed(path, old), "backend supervisor did not recover")
        rpc(namespace, "verify")
        summary["backend_crash"] = rpc(namespace)
        print("PASS supervisor recovered abrupt backend exit", flush=True)
        inflight_calls(namespace, path, args.logs)
        cleanup_claim(namespace, "block", "workload", path)
        wait(lambda: not devices() and not processes() and not controls(), "normal unstage leaked devices")
        print("PASS unstage after recovery: zero devices/backends/control allocations", flush=True)
        patch(TEST_IMAGE, original_args + ["--recovery-timeout=3s"])
        create_pvc(namespace, "block")
        create_pod(namespace, "workload", "block", True)
        started(namespace)
        path = state_path(namespace)
        device = json.loads(path.read_text())["device"]
        rpc(namespace, "verify")
        rpc(namespace, "expect-eio")
        with MARKER.open("x") as marker:
            marker.write(namespace)
        began = time.monotonic()
        crash_backend(path)
        eventually_status(namespace, lambda v: v["InFlight"], "write did not wait")
        rpc(namespace, "pending-read")
        failed = eventually_status(namespace, lambda v: v["FailChecks"] >= 100 and v["PendingReadEIO"],
                                   "timeout did not produce persistent EIO for pending/later reads/writes")
        assert json.loads(path.read_text())["recovery_error"]
        assert pathlib.Path(device).exists() and len(devices()) == 1
        summary["timeout"] = {"observed_after_seconds": time.monotonic() - began, "workload": failed}
        print("PASS time limit: pending and later held-descriptor reads/writes all EIO; device retained", json.dumps(failed),
              flush=True)
        before = failed["FailChecks"]
        remove_plugin()
        eventually_status(namespace, lambda v: v["FailChecks"] > before + 20,
                          "EIO state did not survive another plugin restart")
        assert pathlib.Path(device).exists()
        print("PASS fail mode is sticky across plugin restart", flush=True)
        cleanup_claim(namespace, "block", "workload", path)
        wait(lambda: not devices() and not processes() and not controls(), "fail-mode unstage leaked devices")
        print("PASS unstage after fail mode: zero devices/backends/control allocations", flush=True)
        (args.logs / "result.json").write_text(json.dumps(summary, indent=2))
        print("PASS recovery workload; no mismatches or successful short/zero I/O", flush=True)
    finally:
        if MARKER.exists():
            if MARKER.read_text() != namespace:
                raise RuntimeError("test marker ownership changed; refusing removal")
            print("removing exact owned fault marker", MARKER, flush=True)
            MARKER.unlink()
        kubectl("delete", "namespace", namespace, "--wait=true", "--timeout=180s")
        patch(original_image, original_args)
    assert not devices() and not processes() and not controls()
    assert not list((BACKING / "volumes").iterdir()) and not list((BACKING / ".csi-state").iterdir())
    print("PASS original DaemonSet image/args restored; backing volumes/state empty", flush=True)


if __name__ == "__main__":
    main()
