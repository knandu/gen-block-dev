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

RWO is **not** a single-pod guarantee: SINGLE_NODE_WRITER and
SINGLE_NODE_MULTI_WRITER permit multiple publications on the same node. RWOP
maps to SINGLE_NODE_SINGLE_WRITER, for which a second target is rejected.
None of these modes coordinates application writes. Concurrent raw-block
writers must coordinate offsets/ownership themselves; there is no cluster
filesystem, distributed I/O lock, or automatic conflict resolution. The CSI
operation lock serializes lifecycle RPCs, not application I/O.

### Shared generated contents with a StorageClass seed

Set the same explicit seed and block size to get the same never-written bytes
at the same block address across otherwise independent volumes:

```yaml
apiVersion: storage.k8s.io/v1
kind: StorageClass
metadata:
  name: genblock-shared-seed
provisioner: genblock.csi.kirubanandan.me
volumeBindingMode: WaitForFirstConsumer
reclaimPolicy: Delete
parameters:
  seed: "123"
  blockSize: "4096"
```

Each PVC still has its own UUID, backing files, writes and lifecycle. A shared
seed is not shared writable storage, deduplication, or a clone. Omitting `seed`
retains the per-request-name deterministic default.

## Definition and lifecycle

- Definitions: `/var/lib/genblock-backing/volumes/<UUID>/`.
- CSI state: `/var/lib/genblock-backing/.csi-state/<UUID>.json`, deliberately
  outside the engine's strict volume-directory layout.
- UUID: v5, URL namespace, name `genblock.csi.kirubanandan.me/<CSI request name>`.
  Default seed: first eight SHA-256 bytes of the same name, big endian.
- StorageClass parameters: optional unsigned decimal `seed` and `blockSize`.
  Block size defaults to 4096; supported powers of two are 512 through 4096.
  New requested capacities round up to block alignment; an unspecified capacity
  defaults to 1 GiB. Logical capacity is thin-provisioned.
- GetCapacity advertises the backing filesystem's **physical available bytes**
  (`statfs` Bavail times block size), not the maximum synthetic volume size.
  This is a changing free-space snapshot, not a reservation or write guarantee.
  Keep the per-node provisioner in WFFC mode with immediate binding and
  CSIStorageCapacity publishing disabled: its selected-node path can provision
  a sparse logical volume larger than free space. Immediate-binding ownership
  checks compare requests against GetCapacity and may reject such volumes.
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
Before backing-file creation it also compares the container path's `st_dev`
with that host entry's major:minor, rejecting a stale bind of the OS filesystem.
The backing mount uses HostToContainer propagation. Startup waits without
creating backing directories until both checks pass; a startup probe allows
five minutes for a late mount before Kubernetes restarts the container.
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
The abrupt restart can also leave an inactive `ublkcN` kernel control allocation
after `ublkbN` disappears. The seam script now inventories both, reporting this
leak rather than treating an empty `/sys/block` listing as complete cleanup.
It does not delete allocations without proven ownership; this is not recovery.

Direct SIGTERM to the backend also exposed a separate orderly-exit hang in this
kernel/libublksrv environment. The plugin uses the existing stop command instead,
with the added expected-PID guard; recovery is not enabled.

### Startup failure cleanup and remaining leak boundary

A cancelled/timed-out start collects a late or unterminated device announcement,
stops its owned backend, waits for exit (killing only that child if necessary),
then calls `genblock cleanup DEVICE_ID --expected-pid PID`. Cleanup is idempotent
for an absent device, and refuses live devices, another server PID, or
non-genblock metadata.

**Known leak:** ADD_DEV can succeed before the current CLI announces any ID or
records a server PID. If the process dies in that window, this driver cannot
prove which partial kernel allocation it owns. It reports the missing ID or
failed guarded cleanup explicitly and does **not** scan/delete arbitrary ublk
devices. Such an allocation may require manual inspection and approved cleanup.
Closing this gap needs an early allocation/ownership protocol; it is not
silently treated as successfully cleaned up.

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

The opt-in real startup-failure test also checks the kernel control inventory:

```sh
cd csi
go test -race -c -o ../build/driver.test ./internal/driver
cd ..
sudo env LD_LIBRARY_PATH="$LD_LIBRARY_PATH" \
  GENBLOCK_REAL_BINARY="$(realpath build/genblock)" \
  build/driver.test -test.run=TestRealStartupCleanup -test.v
```

Ordinary Go runs skip that root-only test. It is run separately in the lab
against real ublk devices with delayed announcements, including forced exit.

The stdlib-only OCI builder packages the local binary and `ldd`-resolved runtime
libraries, including private libublksrv. Run it only on trusted local binaries.
Images are linux/amd64, tagged `genblock-csi:dev` and `genblock-blockcheck:dev`.
The helper image writes only to the explicitly supplied disposable block volume.

A standard multi-stage Dockerfile is also available, without replacing the
daemonless builder:

```sh
docker build -f csi/Dockerfile -t genblock-csi:dev .
```

It builds Go 1.27.4 and genblock with the same pinned private libublksrv commit,
and copies the native runtime-library closure into a scratch image. It installs
build dependencies only inside build stages, not on the host.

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
sudo python3 csi/tests/backing_mount.py --run
```

The class is non-default; local-path stays default. The DaemonSet is privileged
and mounts /dev, kubelet (Bidirectional propagation), backing storage, CSI sockets
and the host mountinfo file. Each e2e run owns a unique namespace/PVC, performs
aligned O_DIRECT writes beyond 1 PiB and near the end of a 4 PiB device, fsyncs
and verifies both, compares two never-written reads, then checks deletion and
device/process inventories against baseline. `--seam` deletes the node plugin
pod while the consumer holds its descriptor; **do not run it on a shared node**.
The CSI deployment remains installed after tests.
The opt-in backing-mount test requires an idle single-node lab. It temporarily
stops this DaemonSet, unmounts only the existing backing filesystem (no format
or fstab changes), starts the plugin while unmounted, then remounts it. It
requires the same plugin container to become ready, checks config/data/map/state
device numbers against the UUID-selected XFS disk, and verifies through an open
directory descriptor that no files appeared on the underlying OS filesystem.
It restores the mount/DaemonSet and removes its own PVC/pod afterward.
