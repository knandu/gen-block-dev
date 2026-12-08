# Single-node k3s development environment

This is a disposable Linux VM setup, not a production deployment. Keep access
details, kubeconfigs, certificates and cluster tokens outside the repository.
Do not run these installation commands on an existing shared cluster.

## Pinned versions

The following stable versions were selected from the official release feeds:

| Component | Pin |
|---|---|
| Go toolchain | 1.27.4, linux/amd64 |
| k3s / Kubernetes | v1.37.3+k3s1 |
| Bundled containerd | 2.3.7-k3s1 |
| CSI provisioner | registry.k8s.io/sig-storage/csi-provisioner:v6.4.1 |
| Node registrar | registry.k8s.io/sig-storage/csi-node-driver-registrar:v2.18.1 |
| Liveness probe | registry.k8s.io/sig-storage/livenessprobe:v2.20.1 |
| csi-sanity runner | kubernetes-csi/csi-test v5.6.0 |

Use the existing private libublksrv v1.9 installation when building genblock.
Go's version above is the separately installed development toolchain, not the
Go compiler version printed by the k3s binary.

The host must load `ublk_drv` before the plugin starts, including after a reboot.
On a dedicated development node, configure the existing module once:

```sh
sudo modprobe ublk_drv
printf 'ublk_drv\n' | sudo tee /etc/modules-load.d/genblock.conf
test -c /dev/ublk-control
```

The container does not install modules or repair host configuration. A missing
control device is a recovery error, not evidence that a saved allocation is gone.

## Install Go

On a fresh amd64 VM, with no existing `/usr/local/go`:

```sh
set -eu
test ! -e /usr/local/go
work=$(mktemp -d)
curl -fL https://go.dev/dl/go1.27.4.linux-amd64.tar.gz -o "$work/go.tar.gz"
printf '%s  %s\n' \
  7226736c2339719cda28fbf3a54d71aa63bcefe376e98cef00034268dab24840 \
  "$work/go.tar.gz" | sha256sum --check
sudo tar -C /usr/local -xzf "$work/go.tar.gz"
rm -- "$work/go.tar.gz"
rmdir -- "$work"
export PATH=/usr/local/go/bin:$PATH
go version
```

No system-wide shell-profile or linker changes are needed.

## Install k3s

The node name below is a generic development label. The pinned installer
verifies the downloaded k3s binary against its release checksum.

```sh
work=$(mktemp -d)
curl -fL \
  'https://raw.githubusercontent.com/k3s-io/k3s/v1.37.3+k3s1/install.sh' \
  -o "$work/install.sh"
sudo env INSTALL_K3S_VERSION=v1.37.3+k3s1 \
  INSTALL_K3S_EXEC='server --disable traefik --disable servicelb --node-name genblock-dev' \
  sh "$work/install.sh"
rm -- "$work/install.sh"
rmdir -- "$work"
sudo k3s kubectl wait --for=create node/genblock-dev --timeout=180s
sudo k3s kubectl wait --for=condition=Ready node/genblock-dev --timeout=180s
sudo k3s kubectl get nodes
sudo k3s kubectl get pods -n kube-system
sudo k3s kubectl get storageclass
```

Keep `/etc/rancher/k3s/k3s.yaml` root-readable; use `sudo k3s kubectl` instead
of copying credentials into the checkout. Verify CoreDNS, metrics-server and
local-path-provisioner are available. Traefik and ServiceLB must be absent.
The existing `local-path` StorageClass remains the default; do not annotate
the genblock StorageClass as default.

## Cache the pinned CSI sidecars

```sh
sudo k3s ctr images pull --platform linux/amd64 \
  registry.k8s.io/sig-storage/csi-provisioner:v6.4.1
sudo k3s ctr images pull --platform linux/amd64 \
  registry.k8s.io/sig-storage/csi-node-driver-registrar:v2.18.1
sudo k3s ctr images pull --platform linux/amd64 \
  registry.k8s.io/sig-storage/livenessprobe:v2.20.1
```

For version-specific flags, run each image's executable with `--help`. For
example (disconnect stdin so ctr cannot consume a surrounding shell script):

```sh
sudo k3s ctr run --rm \
  registry.k8s.io/sig-storage/csi-provisioner:v6.4.1 \
  provisioner-help /csi-provisioner --help </dev/null
```

Distributed provisioning needs `--node-deployment`, a Downward-API `NODE_NAME`,
topology and the driver's GetCapacity implementation. GetCapacity reports actual
backing free space; it does not reserve space or advertise synthetic capacity.
WFFC's selected-node path does not use immediate-binding ownership capacity
checks. Set
`--node-deployment-immediate-binding=false`, `--strict-topology` and
`--immediate-topology=false` for the WaitForFirstConsumer design. Do not copy
flags or defaults from a different release.

## Backing storage and local images

Provisioning requires a separately mounted filesystem at
`/var/lib/genblock-backing`. The development filesystem is XFS with reflink=1.
Check with `mountpoint -q` and `xfs_info`; never format a discovered disk as
part of cluster startup. The plugin also verifies the **host**
mount: a container's hostPath bind mount alone can hide a missing host mount.
The backing bind uses HostToContainer propagation and the plugin also compares
its `st_dev` with host mountinfo's major:minor, refusing stale mount views.

Build plugin/test images locally and import OCI archives into k3s:

```sh
sudo k3s ctr images import /path/to/local-image.oci.tar
```

Use the matching local image tag and an image pull policy that does not require
a registry push. No container builder daemon or additional host packages have
been installed. See [the CSI build and test instructions](../csi/README.md)
for the daemonless image builder and deployment manifests.

Block mode belongs on the PVC (`volumeMode: Block`), not on StorageClass;
StorageClass has no such field. The initial driver does not format filesystems.
