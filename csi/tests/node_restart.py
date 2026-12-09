"""Opt-in phased orderly-reboot test on an otherwise idle single-node lab.

Run prepare, reboot the node orderly, then verify. Repeat with identity-prepare,
an orderly reboot, and identity-verify. Finally run backing, stuck, and cleanup.
The context file is the ownership manifest; preserve it across the reboots.
"""

import argparse
import json
import os
import pathlib
import signal
import subprocess
import time
import uuid

from e2e import controls, devices, kubectl, processes, wait
from recovery import BACKING, SYSTEM, backend_pid, command, create_pvc, patch, plugin, state_path
from image import build

IMAGE = "genblock-csi-node-restart-test:dev"
FAULT_IMAGE = "genblock-csi-node-restart-fault:dev"
APP_IMAGE = "genblock-blockcheck-node-restart:dev"
HOLD_LABEL = "genblock-test-hold"


def boot():
    return pathlib.Path("/proc/sys/kernel/random/boot_id").read_text().strip()


def save(args, state):
    args.context.write_text(json.dumps(state, indent=2))
    with args.context.open("rb") as file:
        os.fsync(file.fileno())


def app(namespace, ignore_term=False, wait_ready=True):
    arguments = ["--restart-workload"] + (["--ignore-sigterm"] if ignore_term else [])
    kubectl("apply", "-f", "-", value={
        "apiVersion": "apps/v1", "kind": "Deployment", "metadata": {"name": "workload", "namespace": namespace},
        "spec": {"replicas": 1, "strategy": {"type": "Recreate"},
                 "selector": {"matchLabels": {"app": "restart-workload"}},
                 "template": {"metadata": {"labels": {"app": "restart-workload"}},
                 "spec": {"terminationGracePeriodSeconds": 5,
                 "containers": [{"name": "check", "image": APP_IMAGE, "imagePullPolicy": "Never",
                                 "args": arguments,
                                 "volumeDevices": [{"name": "data", "devicePath": "/dev/genblock"}]}],
                 "volumes": [{"name": "data", "persistentVolumeClaim": {"claimName": "block"}}]}}},
    })
    if wait_ready:
        kubectl("rollout", "status", "deployment/workload", "-n", namespace, "--timeout=180s")


def remove_app(namespace):
    kubectl("delete", "deployment", "workload", "-n", namespace, "--wait=true", "--timeout=120s")
    wait(lambda: not json.loads(kubectl("get", "pods", "-n", namespace,
                                      "-l", "app=restart-workload", "-o", "json"))["items"],
         "consumer pods did not terminate")


def status(namespace):
    result = json.loads(kubectl("exec", "-n", namespace, "deployment/workload", "--", "/blockcheck",
                               "--workload-command=verify"))
    assert result["Bad"] == 0, result
    return result


def ready(namespace):
    latest = None

    def check():
        nonlocal latest
        try:
            latest = status(namespace)
            return latest["Flushed"] >= 10
        except (subprocess.CalledProcessError, json.JSONDecodeError, RuntimeError):
            return False
    wait(check, "reboot workload did not resume")
    return latest


def hold(state, held):
    selector = dict(state["selector"])
    if held:
        selector[HOLD_LABEL] = state["namespace"]
    kubectl("patch", "ds", "genblock-node", "-n", SYSTEM, "--type=json", "-p", json.dumps([
        {"op": "replace", "path": "/spec/template/spec/nodeSelector", "value": selector}]))
    if held:
        wait(lambda: not json.loads(kubectl("get", "pods", "-n", SYSTEM, "-l", "app=genblock-node",
                                           "-o", "json"))["items"], "plugin did not stop")
    else:
        kubectl("rollout", "status", "ds/genblock-node", "-n", SYSTEM, "--timeout=180s")


def image(args, name, binary, filename):
    files = {"/usr/local/bin/genblock-csi": args.driver, "/usr/local/bin/genblock": binary}
    for line in command("ldd", binary).splitlines():
        fields = line.strip().split()
        path = fields[fields.index("=>") + 1] if "=>" in fields else fields[0]
        if path.startswith("/"):
            files[path] = pathlib.Path(path)
    archive = args.context.parent / filename
    build(archive, name, files, "/usr/local/bin/genblock-csi")
    command("k3s", "ctr", "images", "import", archive)


def prepare(args):
    if args.context.exists() or devices() or processes() or controls():
        raise RuntimeError("requires a fresh context and idle device baseline")
    if list((BACKING / "volumes").iterdir()) or list((BACKING / ".csi-state").iterdir()):
        raise RuntimeError("requires empty volumes/state")
    original = json.loads(kubectl("get", "ds", "genblock-node", "-n", SYSTEM, "-o", "json"))
    spec = original["spec"]["template"]["spec"]
    arguments = list(spec["containers"][0].get("args", []))
    if not any(value.startswith("--host-system-bus=") for value in arguments):
        arguments.append("--host-system-bus=/host/system_bus_socket")
    state = {"namespace": "genblock-reboot-" + uuid.uuid4().hex[:8],
             "image": spec["containers"][0]["image"], "args": arguments,
             "restore_template": original["spec"]["template"],
             "selector": spec["nodeSelector"], "kernel": os.uname().release, "results": {}}
    save(args, state)
    image(args, IMAGE, args.genblock, "node-restart.oci.tar")
    image(args, FAULT_IMAGE, args.test_genblock, "node-restart-fault.oci.tar")
    archive = args.context.parent / "node-restart-app.oci.tar"
    build(archive, APP_IMAGE, {"/blockcheck": args.blockcheck}, "/blockcheck")
    command("k3s", "ctr", "images", "import", archive)
    kubectl("create", "namespace", state["namespace"])
    pending = kubectl("create", "--dry-run=client", "-f",
                      pathlib.Path(__file__).resolve().parents[1] / "deploy/driver.yaml", "-o", "json")
    items = []
    while pending.strip():
        pending = pending.lstrip()
        item, end = json.JSONDecoder().raw_decode(pending)
        items.append(item)
        pending = pending[end:]
    for item in items:
        if item["kind"] == "DaemonSet":
            container = item["spec"]["template"]["spec"]["containers"][0]
            container["image"], container["args"] = IMAGE, state["args"]
    kubectl("apply", "-f", "-", value={"apiVersion": "v1", "kind": "List", "items": items})
    kubectl("rollout", "status", "ds/genblock-node", "-n", SYSTEM, "--timeout=180s")
    create_pvc(state["namespace"], "block")
    app(state["namespace"])
    checkpoint(args, state)


def checkpoint(args, state):
    before = ready(state["namespace"])
    path = state_path(state["namespace"])
    state.update({"boot": boot(), "before": before, "path": str(path),
                  "old_device": json.loads(path.read_text())["device"], "verify_key": "orderly_reboot"})
    save(args, state)
    print("READY orderly reboot while checksummed writes continue", before, flush=True)


def verify(args, state, identity=False):
    assert boot() != state["boot"], "node did not reboot"
    assert os.uname().release == state["kernel"], "unexpected kernel change"
    namespace = state["namespace"]
    foreign = None
    log = None
    try:
        if identity:
            assert not devices() and not processes() and not controls()
            volume = args.context.parent / ("foreign-" + namespace)
            assert not volume.exists()
            command(args.genblock, "create", volume, 16777216, "--directory")
            log = (args.context.parent / "foreign.log").open("w+")
            foreign = subprocess.Popen([str(args.genblock), "start", str(volume)],
                                       stdout=log, stderr=log)
            wait(lambda: "/dev/ublkb" in (args.context.parent / "foreign.log").read_text(),
                 "owned unrelated device did not start")
            device = next(line for line in (args.context.parent / "foreign.log").read_text().splitlines()
                          if line.startswith("/dev/ublkb"))
            assert device == state["old_device"], (device, state["old_device"])
            foreign_info = json.loads(command(args.probe, device.removeprefix("/dev/ublkb")))
            assert foreign_info["pid"] == foreign.pid and foreign_info["state"] == 1
            print("confirmed owned unrelated allocation at old ID", foreign_info, flush=True)
            hold(state, False)
            app(namespace)
        after = ready(namespace)
        assert after["BootVerified"] >= state["before"]["Flushed"], (state["before"], after)
        current = json.loads(pathlib.Path(state["path"]).read_text())
        runtime = (BACKING / "volumes" / current["volume_id"] / ".genblock-runtime").read_text()
        assert "boot_id " + boot() in runtime and not current.get("recovery_error")
        if identity:
            assert current["device"] != state["old_device"], current
            assert json.loads(command(args.probe, device.removeprefix("/dev/ublkb"))) == foreign_info
        key = "identity_after_reboot" if identity else state.get("verify_key", "orderly_reboot")
        if key == "ignoring_sigterm":
            assert after["PreviousIgnoredSIGTERM"] >= 1, "consumer did not persist its ignored SIGTERM"
        state["results"][key] = after
        save(args, state)
        print("PASS", key, json.dumps(after), "device=" + current["device"], flush=True)
    finally:
        if foreign:
            print("stopping exact owned unrelated allocation", foreign.pid, flush=True)
            foreign.terminate()
            assert foreign.wait(timeout=20) == 0
            log.close()
            command(args.genblock, "delete", volume)


def identity_prepare(args, state):
    state.update({"boot": boot(), "before": ready(state["namespace"]),
                  "old_device": json.loads(pathlib.Path(state["path"]).read_text())["device"]})
    path = pathlib.Path(state["path"])
    current = json.loads(path.read_text())
    runtime = BACKING / "volumes" / current["volume_id"] / ".genblock-runtime"
    saved_state, saved_runtime = path.read_bytes(), runtime.read_bytes()
    remove_app(state["namespace"])
    wait(lambda: not devices() and not processes() and not controls(), "identity fixture did not unstage")
    hold(state, True)
    # Restore the actual old-boot records, not an allocation. This simulates
    # stale crash state without stranding a recoverable device during reboot.
    path.write_bytes(saved_state)
    runtime.write_bytes(saved_runtime)
    for file in (path, runtime):
        with file.open("rb") as stream:
            os.fsync(stream.fileno())
    save(args, state)
    print("READY identity reboot; saved records restored, zero kernel devices, plugin held",
          state["before"], flush=True)


def idle_prepare(args, state):
    checkpoint(args, state)
    current = json.loads(pathlib.Path(state["path"]).read_text())
    state["idle_stage"] = current
    remove_app(state["namespace"])
    wait(lambda: not devices() and not processes() and not controls(), "idle fixture did not unstage")
    command(args.client, "--id=" + current["volume_id"], "--stage=" + current["staging_target"],
            "--access-mode=" + str(current["access_mode"]))
    assert not json.loads(pathlib.Path(state["path"]).read_text())["publications"]
    save(args, state)
    print("READY idle staged volume, no app I/O", flush=True)


def idle_verify(args, state):
    assert boot() != state["boot"] and os.uname().release == state["kernel"]
    current = state["idle_stage"]
    command(args.client, "--id=" + current["volume_id"], "--stage=" + current["staging_target"],
            "--operation=unstage")
    wait(lambda: not devices() and not processes() and not controls(), "idle reboot did not unstage")
    state["results"]["idle_reboot"] = "clean; orderly stopped and unstaged"
    app(state["namespace"])
    after = ready(state["namespace"])
    assert after["BootVerified"] >= state["before"]["Flushed"]
    save(args, state)
    print("PASS idle reboot and preserved flushed blocks", after, flush=True)


def ignore_prepare(args, state):
    app(state["namespace"], True)
    checkpoint(args, state)
    state["verify_key"] = "ignoring_sigterm"
    save(args, state)
    print("READY consumer logs SIGTERM but keeps writing until kubelet SIGKILL", flush=True)


def backing(args, state):
    namespace = state["namespace"]
    before = ready(namespace)
    remove_app(namespace)
    wait(lambda: not devices() and not processes() and not controls(), "workload did not unstage")
    hold(state, True)
    mount = json.loads(command("findmnt", "-J", "-M", BACKING))["filesystems"][0]
    assert mount["target"] == str(BACKING) and mount["fstype"] == "xfs", mount
    print("confirmed exact backing unmount target", mount, flush=True)
    command("umount", BACKING)
    try:
        baseline = sorted(str(path) for path in BACKING.iterdir())
        hold_selector = dict(state["selector"])
        kubectl("patch", "ds", "genblock-node", "-n", SYSTEM, "--type=json", "-p", json.dumps([
            {"op": "replace", "path": "/spec/template/spec/nodeSelector", "value": hold_selector}]))
        app(namespace, wait_ready=False)
        time.sleep(12)
        pod = plugin()
        text = kubectl("logs", pod["metadata"]["name"], "-n", SYSTEM, "-c", "plugin")
        assert "waiting for backing mount" in text, text
        assert not devices() and not processes() and not controls()
        assert sorted(str(path) for path in BACKING.iterdir()) == baseline
        print("PASS unmounted backing: explicit mount error, no stages or underlying files", flush=True)
    finally:
        command("mount", BACKING)
    after = ready(namespace)
    assert after["BootVerified"] >= before["Flushed"], (before, after)
    state["results"]["late_backing"] = after
    save(args, state)
    print("PASS backing mount appears: staging and flushed-data verification resume", after, flush=True)


def stuck(args, state):
    namespace = state["namespace"]
    ready(namespace)
    pod = plugin()
    container = pod["spec"]["containers"][0]
    env = list(container.get("env", []))
    env.append({"name": "GENBLOCK_TEST_FAIL_RECOVERY", "value": "1"})
    kubectl("patch", "ds", "genblock-node", "-n", SYSTEM, "--type=json", "-p", json.dumps([
        {"op": "replace", "path": "/spec/template/spec/containers/0/image", "value": FAULT_IMAGE},
        {"op": "add", "path": "/spec/template/spec/containers/0/env", "value": env}]))
    path = pathlib.Path(state["path"])

    def failed():
        current = json.loads(path.read_text())
        return current if current.get("recovery_condition") == "StuckRecovery" else None
    current = None

    def condition():
        nonlocal current
        current = failed()
        return current
    wait(condition, "interrupted recovery did not become StuckRecovery")
    result = subprocess.run([str(args.client), "--id=" + current["volume_id"],
                             "--stage=" + current["staging_target"]], capture_output=True, text=True, timeout=30)
    assert result.returncode != 0 and "stuck recovery" in result.stderr, result
    result = subprocess.run([str(args.client), "--id=" + current["volume_id"],
                             "--stage=" + current["staging_target"], "--operation=condition"],
                            capture_output=True, text=True, timeout=30, check=True)
    assert '"status":2' in result.stderr and "StuckRecovery" in result.stderr, result.stderr
    state["results"]["stuck"] = {"stage_refused": True, "abnormal_condition": True}
    save(args, state)
    print("PASS interrupted recovery: Stage failed, CSI volume condition abnormal, device preserved", flush=True)
    info = json.loads(command(args.probe, current["device"].removeprefix("/dev/ublkb")))
    assert info["state"] == 2 and info["flags"] & 24 == 24
    print("confirmed exact owned operator-stop target", info, flush=True)
    kubectl("scale", "deployment", "workload", "-n", namespace, "--replicas=0")
    command(args.genblock, "stop", "--volume", BACKING / "volumes" / current["volume_id"])
    remove_app(namespace)
    kubectl("patch", "ds", "genblock-node", "-n", SYSTEM, "--type=json", "-p", json.dumps([
        {"op": "replace", "path": "/spec/template/spec/containers/0/env",
         "value": [item for item in env if item["name"] != "GENBLOCK_TEST_FAIL_RECOVERY"]}]))
    patch(IMAGE, state["args"])


def cleanup(args, state):
    hold(state, False)
    kubectl("delete", "namespace", state["namespace"], "--wait=true", "--timeout=180s")
    if "restore_template" in state:
        kubectl("patch", "ds", "genblock-node", "-n", SYSTEM, "--type=json", "-p", json.dumps([
            {"op": "replace", "path": "/spec/template", "value": state["restore_template"]}]))
        kubectl("rollout", "status", "ds/genblock-node", "-n", SYSTEM, "--timeout=180s")
    else:
        patch(state["image"], state["args"])
    wait(lambda: not devices() and not processes() and not controls(), "test devices remain")
    assert not list((BACKING / "volumes").iterdir()) and not list((BACKING / ".csi-state").iterdir())
    for name in (IMAGE, FAULT_IMAGE, APP_IMAGE):
        print("removing exact inactive test image", name, flush=True)
        command("k3s", "ctr", "images", "remove", "docker.io/library/" + name)
    state["results"]["cleanup"] = "zero devices/backends/volumes/state; test images removed"
    save(args, state)
    print("PASS cleanup; original production image/args/selector restored", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("phase", choices=["prepare", "checkpoint", "verify", "identity-prepare", "identity-verify",
                                        "idle-prepare", "idle-verify", "ignore-prepare", "backing", "stuck", "cleanup"])
    for name in ("context", "driver", "genblock", "test-genblock", "blockcheck", "probe", "client"):
        parser.add_argument("--" + name, type=pathlib.Path, required=True)
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error("requires root on an idle approved lab node")
    if args.phase == "prepare":
        prepare(args)
        return
    state = json.loads(args.context.read_text())
    assert state["namespace"].startswith("genblock-reboot-")
    if args.phase == "verify":
        verify(args, state)
    elif args.phase == "identity-verify":
        verify(args, state, True)
    else:
        {"checkpoint": checkpoint, "identity-prepare": identity_prepare, "backing": backing,
         "idle-prepare": idle_prepare, "idle-verify": idle_verify, "ignore-prepare": ignore_prepare,
         "stuck": stuck, "cleanup": cleanup}[args.phase](args, state)


if __name__ == "__main__":
    main()
