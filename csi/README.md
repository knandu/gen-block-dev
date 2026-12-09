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

## Lifecycle findings and evidence

This bounded experiment separates volume identity from backend-process,
kernel-device and application-descriptor lifetimes. The persistent backing
directory and its UUID identify the volume; a saved device number is only a
hint. Reconciliation checks `boot_id`, kernel `diskseq`, UUID, parameters and
server ownership before recovering an allocation or staging a fresh one.
It must **never adopt or remove an unrelated device**. After reboot, the data
directory survives but the old kernel allocation does not; a missing backing
mount is an error, not permission to create files on the underlying filesystem.

| Boundary observed | Failure semantics and chosen response |
|---|---|
| Device deleted with an application descriptor still open | Later reads returned successful EOF in the observed case, not necessarily EIO. Deletion is not a transparent recovery deadline. |
| Recoverable device loses its server | Pending I/O can wait indefinitely. Ordinary plugin restart detaches, then a replacement server performs identity-checked recovery. |
| Normal recovery exceeds its deadline | An EIO-only server retains the device and errors pending and later I/O. This requires a server that can attach; it is not kernel fail-fast. |
| Exit after START_RECOVERY, before queue readiness | A second takeover can be refused, leaving sticky `StuckRecovery`, failed Stage/Publish and abnormal health. Even an EIO server cannot attach; operator removal can expose EOF on held descriptors. |
| Node shutdown with staged recoverable devices | Detaching can leave shutdown readers waiting for a server that will never return; LVM's shutdown scan demonstrated this. Use graceful ordering and orderly backend stop instead. |

Genblock-owned fallible preparation was moved before START_RECOVERY, but
libublksrv initialization and queue readiness still leave a takeover hazard:
it was **reduced, not eliminated**. See [the kernel boundary and operator
procedure](#interrupted-recovery-and-operator-action).

Restart and shutdown therefore cannot share one SIGTERM policy. The plugin
queries host logind/systemd state; a definite ordinary restart detaches.
Shutdown or ambiguous/failed detection rejects new stages/publications, briefly
drains kubelet cleanup with the CSI listener alive, then orderly stops remaining
owned backends. Conservative detection sacrifices descriptor continuity on an
ordinary restart if detection fails: removal can produce errors or EOF.
[Shutdown ordering](#graceful-node-shutdown) depends on kubelet's graceful
shutdown budget and critical plugin priority, not priority alone.

Checking kubelet settings alone was insufficient: a later distribution logind
drop-in capped the effective inhibitor delay at 30 seconds. The
[deployment instructions](../docs/dev-cluster.md#graceful-node-shutdown)
include a later operator-managed 150-second override and verification of the
actual kubelet delay lock. LVM filtering is recommended hygiene, not this fix.

### Evidence and limits

- [Native recovery tests](../tests/recovery.py) and the
  [pod/process recovery workload](tests/recovery.py) verify acknowledged writes
  after process crashes. [Reboot tests](tests/node_restart.py) instead verify
  flushed checkpoints. No torn blocks were observed in the tested scenarios;
  neither result guarantees atomic writes or power-loss durability.
- Reboot cases are bounded observations on the tested kernel/environment, not
  statistical reliability measurements. The foreign-ID test reconstructs stale
  state: it saves real records, unstages, restores those records, reboots, then
  occupies the old ID before releasing the plugin. It tests reconciliation,
  not persistence ordering during a real crash.
- A standalone-sanity run collided with the cluster supervisor over shared
  `.csi-state`, leaving stale/error records. The clean run stopped the cluster
  supervisor first; two independent supervisors must not share that state.
- Public result summaries are in [standalone recovery](https://github.com/knandu/gen-block-dev/pull/6),
  [CSI recovery](https://github.com/knandu/gen-block-dev/pull/7) and
  [reboot/shutdown validation](https://github.com/knandu/gen-block-dev/pull/9).
  These link the findings to implementation and tests, not to public raw logs:
  the retained lab archives are private. Hard power-off, multi-node operation
  and production reliability claims remain outside this experiment.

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
An ordinary plugin restart detaches its children without deleting devices; an
abrupt process/pod exit also leaves them waiting. Node shutdown instead drains
and orderly stops the devices as described below. Startup reconciles every staged
`.csi-state` record, and a supervisor recovers unexpected backend exits while
the plugin runs. Reconciliation is independent per volume and does not block the
CSI listener. Concurrent lifecycle RPCs return ABORTED; unavailable backends
return UNAVAILABLE while waiting for reconciliation.

Reconciliation uses `genblock recover --volume DIR --restart-if-missing`, taking
the engine lock and verifying the volume UUID and parameters before changing a
runtime record. A waiting device from this boot is recovered only after the
existing server-PID, flags, parameters and disk-incarnation checks pass.
If the allocation is missing, belongs to an earlier boot, or its ID has been
reused (different kernel `diskseq`), genblock discards only the stale volume's
runtime record and asks the kernel to allocate a **fresh** device. It never
adopts, signals or deletes the allocation now using the old ID. Kernel devices
do not survive a reboot; backing volume directories do.

Both the startup scan and an idempotent NodeStage call reconcile saved state.
The new device path/number replaces stale CSI hints; unmounted publication
entries are pruned so a new pod can publish. Replacing a device underneath an
existing publication is refused. UUID/parameter corruption and other ownership
verification failures remain errors rather than permission to adopt a device.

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
- User recovery covers process and pod restarts. An **orderly node reboot**
  uses a fresh device from the same directory, not recovery of a vanished
  kernel allocation. Only writes acknowledged **and flushed** before the reboot
  are covered by the reboot test. Hard power-off/unflushed-data guarantees and
  multi-node operation are out of scope. Non-recoverable devices cannot be adopted.
- REISSUE can replay an operation already applied before its reply. It does not
  provide atomic writes, application crash consistency or multi-writer ordering.
- Timings from nested virtualization are relative, not performance claims.

### Graceful node shutdown

**Required:** enable kubelet graceful node shutdown before relying on orderly
reboots with staged recoverable volumes. The example uses
`shutdownGracePeriod: 150s` and `shutdownGracePeriodCriticalPods: 60s`; see
[the k3s configuration](../docs/dev-cluster.md#graceful-node-shutdown).
This gives ordinary applications up to 90 seconds before critical pods.
The DaemonSet has `priorityClassName: system-node-critical` and a 45-second
termination grace period, fitting inside the final 60-second critical window.

On SIGTERM the plugin queries the **host** system bus: logind's
`PreparingForShutdown` and systemd's `SystemState`. Only a successful negative
shutdown query with a running/degraded host selects restart detach. Shutdown,
unavailable detection, or an ambiguous host state selects orderly stop.
The socket is mounted from `/run/dbus/system_bus_socket`; a read-only socket
mount does not itself restrict D-Bus methods. The plugin only queries properties.
No host command or LVM configuration is changed by the plugin.

During node shutdown it refuses new stages/publications, keeps the CSI listener
and backends serving for up to five seconds so kubelet can unpublish/unstage,
then orderly stops all remaining owned servers. It also stops identity-verified
waiting allocations recorded in `.csi-state`, never guessed kernel IDs.
Backend stops run concurrently within a 30-second budget, after at most two
seconds for detection. A missing runtime after orderly stop is staged fresh
under the volume lock on the next boot. Remaining CSI hints are reconciled then.

Failing closed trades pod-restart availability for node-shutdown safety:
if the host bus is unavailable during an ordinary pod restart, devices are
deleted rather than detached. Applications still holding those devices can
receive **I/O errors or successful EOF**, including short reads; they must close
and reopen the device through a new stage/publication. Do not treat this as
transparent recovery. **An abrupt plugin kill during node shutdown can still
leave recoverable I/O waiting indefinitely and hang shutdown.** Kubelet's
graceful ordering is required; priority alone is not sufficient. Hard power loss
and multi-node operation remain out of scope.

LVM filtering of `/dev/ublkb*` is recommended node hygiene, **not the shutdown
fix**: other readers can also block on an unserved recoverable device.
An operator can add a reject rule such as `"r|^/dev/ublkb[0-9]+$|"` to the
appropriate LVM device filter, preserving existing rules and validating it for
that node's LVM version/device-file configuration. This project never edits
`lvm.conf` automatically.

### Interrupted recovery and operator action

The Ubuntu 6.8 source explains the early-setup boundary:
[`drivers/block/ublk_drv.c`](https://git.launchpad.net/~ubuntu-kernel/ubuntu/+source/linux/+git/noble/tree/drivers/block/ublk_drv.c?h=Ubuntu-6.8.0-147.147)
lines **2824-2831** return EINVAL when `nr_queues_ready` is zero.
START_RECOVERY resets that counter at **2851-2857**; it is incremented only when
all queue FETCH requests are ready at **1775-1786**. An exit between takeover
and queue readiness therefore leaves the next START_RECOVERY refused. This is
a **kernel rule**, not a genblock identity policy. Opening the character device
before START_RECOVERY is not an alternative: **1426-1434** set UB_STATE_OPEN on
open and **2845-2848** refuse takeover while it is open. The old process's mmap
owner is also reset only at **2853-2854**.

The plugin persists `recovery_condition: StuckRecovery`, returns
FailedPrecondition from Stage/Publish, and exposes CSI NodeGetVolumeHealth
INACCESSIBLE with reason `StuckRecovery`. It does not retry an impossible EIO
attachment or report a successful stage. Consumers must query the advertised
GET_VOLUME_HEALTH capability; no Kubernetes health-monitor sidecar is installed
by this example.

Genblock now opens/checks the volume, allocates the I/O buffers, creates the
worker thread, prepares JSON and checks affinity/run-directory setup before
START_RECOVERY. libublksrv v1.9's device initialization (character-device/PID-file
open and target setup) and queue initialization (mmap, io_uring and internal
allocations) remain after takeover: its public API does not separate those
steps. The window is reduced, **not eliminated**.

To clear a confirmed stuck allocation, prevent application restarts, identify
the exact volume, then use `genblock stop --volume DIR`. That operation validates
the runtime UUID/boot/diskseq/PID/parameters before STOP/DEL. Pending I/O fails
with EIO; **later reads on held descriptors can return successful EOF**.
This is destructive device removal, not safe
fail-mode recovery. Stop/recreate the application so it closes those descriptors;
let kubelet unpublish and unstage (clearing CSI's terminal error), then stage
again to obtain a fresh device. Do not edit records or delete an ID that now
belongs to another allocation. The backing data is retained, but application
recovery/consistency after unacknowledged writes is the operator's responsibility.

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
Stop any cluster plugin using the same backing/state directory before running
the standalone driver, and restore it afterwards: two independent supervisors
must not reconcile the same state concurrently.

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

`csi/tests/node_restart.py` is a separate, opt-in phased single-node test.
Build `csi/tests/restart-client` and `blockcheck`, plus the privileged CMake test
adapter. Supply `--context RESULTS/reboot.json --driver BUILD/genblock-csi
--genblock BUILD/genblock --test-genblock BUILD/recovery_test_driver
--blockcheck BUILD/blockcheck --probe BUILD/ublk_probe --client BUILD/restart-client`
to each phase. Run `prepare`, perform an approved **orderly reboot**, then run
`verify`. For the idle staged-device case, run `idle-prepare`, reboot, then
`idle-verify`. For an application that continues writing after SIGTERM, run
`ignore-prepare`, reboot, then `verify`; the durable checkpoint records that the
previous process received the signal. The workload Deployment recreates the
consumer after kubelet marks the old pod shut down.
Run `identity-prepare`, reboot orderly again, then `identity-verify`
(the plugin is held until an owned unrelated device occupies the old ID).
This fixture preserves the actual stale records but unstages before reboot,
so it does not depend on intentionally leaving an unserved device at shutdown.
Finish with `backing`, `stuck`, and `cleanup`. The app's append-only, checksummed
4 KiB workload flushes data before atomically sized checkpoint writes and another
flush; after reboot it verifies every checkpointed block before continuing.
This tests neither hard power-off nor atomic-write guarantees. Preserve the
context ownership manifest across reboots; cleanup restores the original
DaemonSet and removes the three test image tags.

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
