# Experimental node-local block CSI driver

Driver: `genblock.csi.kirubanandan.me`; topology:
`genblock.csi.kirubanandan.me/node`. This layer depends on the volume-directory
and inspect changes. It is a lab driver, not production storage.

One binary implements identity, controller and node services. Each node runs
its own provisioner; `WaitForFirstConsumer` selects local topology. Volumes
cannot move to another node. Block PVCs only: no filesystems, snapshots, clones,
expansion or capacity reservations.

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

### Process and plugin-pod recovery

Every newly staged backend starts with `--recoverable --detach-on-signal`.
Plugin shutdown detaches its children without deleting devices; an abrupt
process/pod exit also leaves them waiting. Startup reconciles every staged
`.csi-state` record, and a supervisor recovers unexpected backend exits while
the plugin runs. Reconciliation is independent per volume and does not block the
CSI listener. Concurrent lifecycle RPCs return ABORTED; unavailable backends
return UNAVAILABLE while waiting for reconciliation.

Recovery uses `genblock recover --volume DIR`, taking the engine lock and
verifying UUID, boot/device incarnation, recorded server PID, flags and all
device parameters. The recovered path/device number must also match CSI state.
The driver never signals an inherited PID or replaces an unknown/reused device.
Verification failures persist a per-volume error; NodeStage/NodePublish fail
clearly rather than starting a fresh device.

`--recovery-timeout=60s` bounds normal recovery attempts from their launch in a
running plugin (startup reconciliation or supervision). To configure it, add
the flag to the plugin's DaemonSet args. On expiry the driver persists an error
and launches `genblock recover --volume DIR --fail-io --detach-on-signal`.
This completes the same identity-checked recovery but **every queued operation
returns EIO**, including pending and later reads/writes on existing descriptors.
The device and its capacity stay present: deleting it here would allow later
held-descriptor reads to return successful EOF. Fail mode is sticky across
further plugin restarts and ends only at unstage; NodeStage/NodePublish keep
returning FAILED_PRECONDITION. NodeUnstage still orderly stops/deletes the owned
server after all publications are removed.

Limits:

- This kernel has no fail-fast-without-a-server mode. If no plugin is running,
  I/O can wait indefinitely. The configured timeout bounds normal recovery
  attempts, not the time for a missing plugin to return or for an EIO server to
  attach. EIO attachment itself is retried and uses the same identity checks.
- Corrupt/foreign identity records are never bypassed to attach even an EIO
  server; operator repair may be needed while I/O remains waiting.
- An extra fault injection on the tested kernel found that exiting after
  START_RECOVERY but before queue setup can leave a QUIESCED device for which
  another START_RECOVERY returns EINVAL. Recovery errors preserve that device
  rather than deleting it, but the plugin cannot attach even an EIO server in
  this state. Operator action is required; the timeout is not a kernel-level
  guarantee against every interrupted recovery-setup failure.
- Recovery covers process and pod restarts, **not node reboot or power loss**.
  Devices originally created without recovery cannot be adopted.
- REISSUE can replay an operation already applied before its reply. It does not
  provide atomic writes, application crash consistency or multi-writer ordering.
- Timings from nested virtualization are relative, not performance claims.

### Startup failure cleanup and remaining leak boundary

A cancelled/timed-out start drains an explicitly owned stdout pipe even after
the child exits, so `Cmd.Wait` cannot discard delayed output. It detaches the
child, waits for exit, and stops its own verified runtime record or uses
`genblock cleanup DEVICE_ID --expected-pid PID` for a partial allocation.
A failed second start never removes another server's runtime allocation.
Cancelled recovery only detaches: it never deletes a previously staged device.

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
Run it with `-test.count=10` to repeat both delays ten times.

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

The full recovery test uses a test-image-only proxy to block normal recovery
without weakening production identity checks. Build it and run on an idle
single-node lab after importing the production plugin and blockcheck images:

```sh
cmake -S . -B build -DGENBLOCK_PRIVILEGED_TESTS=ON
cmake --build build --target ublk_probe
(cd csi && CGO_ENABLED=0 go build -o ../build/recovery-proxy ./tests/recovery-proxy)
sudo env LD_LIBRARY_PATH="$LD_LIBRARY_PATH" python3 csi/tests/recovery.py \
  --driver build/genblock-csi --genblock build/genblock \
  --proxy build/recovery-proxy --probe build/ublk_probe --logs /tmp/genblock-recovery-results
```

Its app keeps one O_DIRECT descriptor open, writes self-describing/checksummed
4 KiB blocks, records successful writes and verifies all acknowledged blocks.
It deletes the plugin pod twenty times, kills one backend, exercises kubelet
stage/publish retries, then blocks recovery until a 3 s test limit expires.
It checks pending and subsequent EIO, sticky fail mode and clean unstage.
The test restores the original DaemonSet image/args and deletes its own namespace.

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
