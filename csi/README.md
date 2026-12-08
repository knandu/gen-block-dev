# Experimental node-local block CSI driver

Driver: `genblock.csi.kirubanandan.me`; topology:
`genblock.csi.kirubanandan.me/node`. This layer depends on the volume-directory
and inspect changes. It is a lab driver, not production storage.

One binary implements identity, controller and node services. Each node runs
its own provisioner; `WaitForFirstConsumer` selects local topology. Volumes
cannot move to another node. Block PVCs only: no filesystems, snapshots, clones,
expansion, capacity reservations, or ublk user recovery.

Supported CSI modes are SINGLE_NODE_WRITER, SINGLE_NODE_SINGLE_WRITER and
SINGLE_NODE_MULTI_WRITER (never multi-node). The latter capability lets the
pinned provisioner distinguish RWO sharing on one node from RWOP's single
publication. `StorageClass` has no `volumeMode`; PVCs must set `volumeMode: Block`.

## Definition and lifecycle

- Definitions: `/var/lib/genblock-backing/volumes/<UUID>/`.
- CSI state: `/var/lib/genblock-backing/.csi-state/<UUID>.json`, deliberately
  outside the engine's strict volume-directory layout.
- UUID: v5, URL namespace, name `genblock.csi.kirubanandan.me/<CSI request name>`.
  Default seed: first eight SHA-256 bytes of the same name, big endian.
- StorageClass parameters: optional unsigned decimal `seed` and `blockSize`.
  Block size defaults to 4096; supported powers of two are 512 through 4096.
  New requested capacities round up to block alignment; an unspecified capacity
  defaults to 1 GiB. Logical capacity is thin-provisioned, not physical free space.
- Create compares inspect's UUID, generator, seed, block size and capacity range.
  A compatible retry succeeds; a conflicting definition returns ALREADY_EXISTS.
- One foreground backend per staged volume. State records PID/start time,
  device identity, staging path, mode and publications, using fsync/rename.
  Device-file bind mounts implement publication; teardown uses orderly
  `genblock stop DEVICE_ID --expected-pid PID`, waits for flush/exit, then deletes
  state. The PID check refuses a device owned by another backend.
- Per-volume concurrent mutations return ABORTED; missing deletes/unpublishes/
  unstages are idempotent. Staged volumes cannot be deleted.

Probe and all storage-mutating operations require an exact host mount at
`/var/lib/genblock-backing`. The DaemonSet reads host `/proc/1/mountinfo` via
a read-only file mount, rather than trusting its own hostPath bind mount.
It never mounts, formats or repairs backing storage. Provision it separately;
`nofail` in fstab is not permission to write onto the OS filesystem.

### Deliberately unsupported restart recovery

Backends remain in the plugin container's cgroup and die when it restarts.
Persisted state is not adopted and an already-staged retry fails clearly until
the workload is unpublished/unstaged. Never use a saved PID to signal a process.
Existing consumer descriptors can become unusable even while the pod is Running.
This PR observes that seam; it does not transparently restart devices.

On the tested kernel, restarting the plugin removed the ublk device and backend.
The holding pod stayed Running, but its direct reads returned **zero bytes with
no syscall error**, not successful full-block reads. Applications must check
short I/O, not merely errno. Normal pod/PVC deletion still cleaned up the volume.

Direct SIGTERM to the backend also exposed a separate orderly-exit hang in this
kernel/libublksrv environment. The plugin uses the existing stop command instead,
with the added expected-PID guard; recovery is not enabled.

## Build on Linux

Use the [pinned development environment](../docs/dev-cluster.md) and the private
libublksrv v1.9 installation. No Docker daemon or registry push is needed.
Run builds and Go tests as an ordinary user:

```sh
export PATH=/usr/local/go/bin:$PATH GOTOOLCHAIN=local
export PKG_CONFIG_PATH=/opt/genblock-deps/ublksrv-v1.9/lib/pkgconfig
export LD_LIBRARY_PATH=/opt/genblock-deps/ublksrv-v1.9/lib
cmake -S . -B build -G Ninja -DCMAKE_BUILD_TYPE=Release
cmake --build build
ctest --test-dir build --output-on-failure
cd csi
go test -race ./...
go vet ./...
test -z "$(gofmt -l .)"
CGO_ENABLED=0 go build -trimpath -o ../build/genblock-csi ./cmd/genblock-csi
CGO_ENABLED=0 go build -trimpath -o ../build/blockcheck ./cmd/blockcheck
cd ..
python3 csi/scripts/image.py --driver build/genblock-csi \
  --genblock build/genblock --blockcheck build/blockcheck --output build/images
sudo k3s ctr images import build/images/plugin.oci.tar
sudo k3s ctr images import build/images/blockcheck.oci.tar
```

The stdlib-only OCI builder packages the local binary and `ldd`-resolved runtime
libraries, including private libublksrv. Run it only on trusted local binaries.
Images are linux/amd64, tagged `genblock-csi:dev` and `genblock-blockcheck:dev`.
The helper image writes only to the explicitly supplied disposable block volume.

## Sanity and cluster tests

Install the pinned runner privately with Go (no host package install):

```sh
go install github.com/kubernetes-csi/csi-test/v5/cmd/csi-sanity@v5.6.0
sudo env LD_LIBRARY_PATH="$LD_LIBRARY_PATH" python3 csi/tests/sanity.py \
  --driver build/genblock-csi --genblock build/genblock \
  --runner "$(go env GOPATH)/bin/csi-sanity" --logs /tmp/genblock-sanity-results
```

Run on an otherwise idle disposable lab. Sanity uses the real backing mount and
ublk; inspect its logs/inventory before retrying a failed run. It does not erase
leftover volumes automatically on failure.

Deploy after the pinned sidecar pulls in the environment guide:

```sh
sudo k3s kubectl apply -f csi/deploy/driver.yaml
sudo k3s kubectl rollout status daemonset/genblock-node \
  -n genblock-system --timeout=180s
sudo python3 csi/tests/e2e.py
sudo python3 csi/tests/e2e.py --access-mode ReadWriteOnce
sudo python3 csi/tests/e2e.py --seam
```

The class is non-default; local-path stays default. The DaemonSet is privileged
and mounts /dev, kubelet (Bidirectional propagation), backing storage, CSI sockets
and the host mountinfo file. Each e2e run owns a unique namespace/PVC, performs
aligned O_DIRECT writes beyond 1 PiB and near the end of a 4 PiB device, fsyncs
and verifies both, compares two never-written reads, then checks deletion and
device/process inventories against baseline. `--seam` deletes the node plugin
pod while the consumer holds its descriptor; **do not run it on a shared node**.
The CSI deployment remains installed after tests.
