# genblock

genblock is a Linux userspace block device for presenting enormous amounts of
stable synthetic data without storing the initial contents. Ordinary filesystems
and applications use ordinary storage interfaces; untouched blocks synthesize
their contents deterministically.

```text
preallocate an ext4 file -> allocated UNWRITTEN extents -> file reads zeroes
clean unmount + recipe precheck + offline conversion
remount the same file    -> INITIALIZED extents         -> generated contents
```

The offline tool converts the file's UNWRITTEN extents to INITIALIZED via
libext2fs, writing filesystem metadata only; file data blocks, size and mappings
are unchanged. It refuses non-GENERATED target blocks unless explicitly overridden.

**Historical normal-ext4 result:** a nearly 16 TiB file on a 1 PiB filesystem,
with **7.534 GiB total backing + map**, including filesystem setup
([evidence](docs/ext4-materialization-testing.md)). Start with the measured
[64 MiB before/after demo](#end-to-end-zero-file-to-generated-file), not that scale.
**Experimental, synthetic data only: [Limitations](#limitations).**

**Requirements:** Linux **6.0+** with ublk enabled and permitted io_uring,
libublksrv 1.9+, liburing 2.2+, and libext2fs for offline conversion.
This is a [source-audited kernel/API floor](docs/kernel-and-discard-notes.md),
not a claim of runtime testing on every release.

**Kubernetes experiment:** the [node-local block CSI driver](csi/README.md)
exposes self-contained volumes as Block PVCs. See the [single-node k3s lab
setup](docs/dev-cluster.md). New stages enable process/pod recovery, including
an EIO-only server on recovery timeout. After an orderly node reboot, CSI can
stage fresh devices from intact volume directories; see the CSI recovery limits.

## Known issue: orderly node reboot

On nodes with staged recoverable volumes, an orderly reboot can hang because a
device waiting for recovery blocks readers, as confirmed with LVM's shutdown scan.
Before rebooting, delete the consuming pods and wait for their volumes to finish
unstaging. The [implemented shutdown handling](csi/README.md#graceful-node-shutdown)
requires kubelet graceful node shutdown; see the
[lifecycle findings](csi/README.md#lifecycle-findings-and-evidence) for evidence
and remaining limits.

<details>
<summary>Names and terminology</summary>

Naming: `gen-block-dev` is this repository; **genblock** is the project and
`genblock` its device CLI. The experimental offline binary remains
`procedural-ext4-materialize`, built from `tools/ext4_materialize.cpp`.
Here **materialize** means converting a file's UNWRITTEN extents to INITIALIZED,
not allocating recipe-map pages. Historical evidence retains the preallocation
wrapper's former name, `materialize-file.py`; current commands use
`tools/preallocate-file.py`.

</details>

## Why

Virtual petabytes are easy. Useful virtual petabytes are harder.

An enormous virtual disk, or an enormous sparse file, usually returns zeroes
where nothing has been stored. That is convenient, but a petabyte of zeroes is
an unusually boring input for compression, deduplication, backup, scanning, or
data-moving experiments. Those systems care about the bytes, not just the size.

**Can ordinary files expose enormous amounts of stable,
nontrivial synthetic data without storing all of it?**

For untouched blocks, the answer can be procedural: generate their contents
deterministically from **persistent device seed + logical block address (LBA)**.
The same block returns the same bytes every time. Filesystem metadata, actual
writes, and exceptions remain real; the bulk initial dataset need not be stored.

**Cheaply presenting synthetic data is the promise, not cheaply storing arbitrary
writes or cheaply processing petabytes.**

## The projection

genblock projects a compact persistent representation into an enormous stable
logical block namespace. A seed defines generated contents, a sparse recipe map
selects each block's content source, sparse backing holds actual writes, and
optional dictionaries provide reusable content.

**This is not compression of an existing petabyte.** It starts with rules and
state and presents their much larger deterministic block address space as an
ordinary Linux device. The untouched dataset can be compact; modifications and
explicit recipes have real storage costs.

```mermaid
%%{init: {"flowchart": {"rankSpacing": 20, "wrappingWidth": 360}, "fontFamily": "Arial", "htmlLabels": true}}%%
flowchart TB
    state["Compact persistent state<br/>Seed + sparse recipe map<br/>Sparse backing + optional dictionaries"]

    subgraph gb["genblock: procedural userspace block device"]
        direction LR
        generated["GENERATED<br/>seed + LBA"]
        written["WRITTEN<br/>backing"]
        zero["ZERO<br/>zeroes"]
        dictionary["DICTIONARY<br/>dictionary"]
        generated ~~~ written ~~~ zero ~~~ dictionary
    end

    logical["Enormous stable logical device<br/>/dev/ublkbN"]
    fs["Ordinary ext4"]
    apps["Ordinary files/applications"]

    state --> gb
    gb -->|"projects into"| logical
    logical --> fs
    fs --> apps
```

Applications still use ordinary files and filesystem calls. They do not need a
genblock API or know how the underlying contents are represented.

### One byte per block

Every logical device block has a **one-byte recipe** selecting its contents:

| Recipe byte | State | Read behavior |
|---|---|---|
| `0` | GENERATED | Generate deterministic data from the saved seed and LBA |
| `1` | WRITTEN | Read the block from the sparse backing file |
| `2` | ZERO | Return zeroes without a stored data block |
| `3..7` | Reserved | Reject the read |
| `8+n` | DICTIONARY n | Read a block from registered dictionary `n`, using modulo addressing |

Both the backing file and the recipe map are sparse. An unwritten byte in a
sparse file reads as zero, so **GENERATED = 0 is deliberate**: map holes describe
generated blocks without initializing a byte for every block.

The map is authoritative, not the backing file's physical allocation. A
GENERATED block ignores stale backing contents; a WRITTEN block uses its backing
contents even if that part of the backing file happens to be a hole.

Storage consumption follows exceptions and modifications rather than untouched
logical capacity. Explicit nonzero recipes also have a map cost, discussed
[below](#recipe-map-cost).

When an application reads an ordinary ext4 file, the request reaches a
Linux block device; its userspace backend consults the recipe map and either
generates bytes, reads backing storage, returns zeroes, or reads a dictionary.
The filesystem does not know which recipe supplied the bytes.

### Writes, forgetting, and zeroing

| Operation | Device behavior |
|---|---|
| Normal WRITE | Store backing data first, then publish WRITTEN |
| DISCARD | Publish GENERATED, then reclaim backing storage where possible |
| WRITE_ZEROES | Publish ZERO, then reclaim backing storage where possible |
| FLUSH / FUA | Synchronize backing data before map metadata |

**DISCARD means "forget this block." WRITE_ZEROES means "remember that this
block contains zeroes."** Trimmed blocks therefore return generated data, not
necessarily zeroes. Reclamation is best effort; the recipe remains authoritative
if hole punching fails. These ordering rules are not a crash-atomic transaction.

The device does **not** advertise discard-as-zero: the live
`blockdev --getdiscardzeroes` result is `0`. WRITE_ZEROES is separately advertised
and implemented as ZERO. Audited e2fsprogs 1.47.0 gates its discard-zero
optimization on that guarantee; the demo explicitly formats with `nodiscard`.
See the [source audit and real-device checks](docs/kernel-and-discard-notes.md#discard-and-zeroes)
for the exact tested boundary, rather than assuming all consumers behave alike.

## Why Linux ublk

[ublk](https://github.com/ublk-org/ublksrv) lets a block device's data path live
in userspace while presenting an ordinary Linux block device, `/dev/ublkbN`.
That makes it possible to test the model under an unmodified filesystem rather
than inventing a filesystem or teaching applications a special read interface.

The implementation is C++20 using libublksrv, sparse files, and a persistent text
configuration containing geometry, seed, and dictionary registrations. Generated
blocks can be read independently; generating block N does not require generating
the preceding blocks.

The current reference implementation uses **one queue and synchronous per-block
processing**. Readability and correctness took priority over throughput.
It is experimental storage, not somewhere to keep important data.

## First experiment: an ordinary enormous filesystem

The device can be formatted with ext4, mounted normally, and used for ordinary
file I/O. The [capacity experiment](docs/ext4-capacity-testing.md) tested this
through 1 PiB with normal allocation and separately through 4 PiB with bigalloc.
Successful cases included known-file writes and exact reads, unmount/remount,
and read-only `e2fsck`, not merely a successful mkfs.

These are the original **1 PiB filesystem** observations:

| Geometry | Filesystem block | Cluster | mkfs | Physical backing + map after mkfs | `e2fsck -fn` |
|---|---|---|---:|---:|---:|
| Normal ext4 | 4 KiB | Not bigalloc | 98.11 s | 6.524 GiB | 84.64 s |
| ext4 bigalloc | 4 KiB | 1 MiB | 0.42 s | 26.320 MiB | 3.15 s |

Bigalloc groups allocation into clusters without changing the 4 KiB filesystem
block size. In this configuration it substantially reduced block-group metadata
and the scattered map pages allocated by metadata writes.
**The tested e2fsprogs tooling warns that clusters greater than 16 times the
block size are experimental; this geometry uses a ratio of 256.**

These are observations, not universal benchmarks: Ubuntu 24.04.5, kernel
6.8.0-147-generic, 16 virtual CPUs, 62 GiB RAM, e2fsprogs 1.47.0, and libublksrv
v1.9. Tests used explicit inode density, lazy initialization, `64bit`/`meta_bg`,
and mounts with background inode-table initialization disabled. XFS hosted the
sparse backing files. Caches were not dropped. The report records exact commands,
allocation checkpoints, and limitations.

This establishes filesystem capacity. It does not yet establish enormous files
whose contents expose generated data.

## Second experiment: enormous files

`truncate` creates file holes, which read as zero without accessing the device.
`fallocate` goes further: ext4 reserves physical filesystem blocks, but records
new allocations as **UNWRITTEN extents**. They also read as zero.

That distinction matters here. The allocated device blocks can already return
nonzero GENERATED data, while the file above them returns zeroes. Ext4
deliberately hides contents it has not initialized, preventing disclosure of
data left by a previous owner of those blocks.

The [preallocation investigation](docs/ext4-large-file-materialization.md)
established both layers independently: FIEMAP (Linux's file-extent mapping
interface) reported allocated unwritten mappings, file reads returned zero, and
raw block-device reads after unmount
matched the recipes and generator. Quiet repeated direct reads recorded no
device read sectors. Positive aggregate counters can also include metadata I/O;
they are not proof of file-data reads.

`tools/preallocate-file.py` is the small `fallocate` wrapper used for that
investigation. **It preallocates; it does not initialize
extents or expose their underlying contents**.

### The Windows concept does not translate directly

The conceptual reference was Windows/NTFS: create or extend a file, allocate
storage, observe zero reads, then advance its valid-data boundary without
writing the contents.

The Windows API is
[`SetFileValidData`](https://learn.microsoft.com/en-us/windows/win32/api/fileapi/nf-fileapi-setfilevaliddata),
often described as SetValidData. It is a restricted, privileged operation, not
a general-purpose shortcut: exposing old allocated contents creates a
data-disclosure risk. It requires the volume-management privilege and excludes,
among other cases, compressed, sparse, and network files.

| Concept | Windows / NTFS | Linux / ext4 |
|---|---|---|
| Allocate file storage | File allocation size / allocated clusters | `fallocate` reserves extents |
| Allocated but not initialized | Allocated bytes beyond valid data length | Allocated UNWRITTEN extents |
| Reads before initialization | Zeroes in uninitialized ranges | Zeroes from unwritten extents |
| Declare existing contents valid without writing data | Supported, privileged `SetFileValidData` | No supported mounted equivalent in the tested configuration |
| Internal state transition | Advance a stream's valid-data boundary | Convert unwritten extents after successful data I/O |
| Approach used here | Motivation; no Windows implementation in this repository | Separate experimental offline libext2fs tool |

NTFS's valid-data boundary and ext4's per-extent state are not identical
structures. The analogy identifies the problem, but does not supply the Linux
operation. Ordinary writes initialize ext4 extents by providing data; they would
also turn our target blocks into WRITTEN and consume backing storage.

Linux has no supported mounted equivalent here. The 2012
[`FALLOC_FL_NO_HIDE_STALE` proposal](https://lwn.net/Articles/492959/)
drew security objections, but [the ABI flag reservation remained](https://lwn.net/Articles/528107/);
it is inaccurate to say the flag itself was simply rejected.
Both the tested Linux 6.8 source and audited current upstream source reject that
reserved bit with `EOPNOTSUPP`, before filesystem dispatch
([exact sources](docs/kernel-and-discard-notes.md#no-hide-stale)).

### The offline experiment

The next step was a separate tool, `procedural-ext4-materialize`. It uses
libext2fs, the filesystem metadata library shipped with e2fsprogs, to change an
already allocated file's extent metadata through public library APIs:

1. Create and preallocate the ordinary file; confirm unwritten zero reads.
2. Cleanly unmount ext4, **keeping the ublk backend running**.
3. Validate the filesystem and every target recipe (GENERATED-only by default);
   record a durable plan and convert
   UNWRITTEN extents to INITIALIZED.
4. Run `e2fsck`, remount, and verify ordinary file reads.

```mermaid
flowchart LR
    subgraph before["Before: mounted ext4"]
        oldfile["huge.dat"] --> unwritten["UNWRITTEN extents"]
        unwritten --> zeroread["File reads: zeroes"]
    end
    unwritten -. "allocated mapping, not data reads" .-> physical["Same physical device blocks"]
    physical --> recipes["GENERATED recipes: seed + LBA"]
    unwritten --> change["Unmount; offline libext2fs<br/>Only filesystem metadata changes"]
    change --> initialized
    subgraph after["After: e2fsck and remount"]
        newfile["huge.dat"] --> initialized["INITIALIZED extents"]
        initialized --> physical
        recipes --> contents["File reads: deterministic procedural contents"]
    end
```

Without the diagram: both versions of the file own the same physical blocks.
Before conversion, ext4 supplies zeroes. After conversion, ext4 reads those
blocks through the same device. Their contents were already defined by the
recipes; the operation changes whether the filesystem exposes them. Bytes are
still generated on demand, not populated during conversion.

The tool writes filesystem metadata, **not target file-data blocks**. File size,
allocation count, and physical mappings stay the same. It does not assign
recipes, turn target GENERATED blocks into WRITTEN, or special-case later reads.
It writes through the actual block device. It separately reads the pinned
definition/backing/map files to bind the running backend and validate recipes;
it never writes those files directly.
The result is an ordinary ext4 file, with no custom filesystem driver.

This is offline administration, not a mounted Linux SetValidData API. The tool
requires a clean, eligible filesystem, holds an exclusive block-device claim,
runs a mandatory integrity preflight, restricts metadata writes, and verifies
postconditions. Its plan and unclean marker aid diagnosis, **not atomicity,
rollback, or guaranteed recovery**. Use disposable filesystems only.
The [design and safety document](docs/ext4-offline-materialization.md) gives the
actual checks and restricted feature set.

### What was validated

The completed [offline experiments](docs/ext4-materialization-testing.md)
established the following device/file combinations:

| Device / filesystem | File | Validated geometry |
|---|---|---|
| 1 GiB | 64 MiB | Normal; bigalloc 64 KiB; bigalloc 1 MiB |
| 8 GiB | 1 GiB | All three |
| 64 GiB | 32 GiB | All three |
| 1 TiB | 1042235895808 B (~970.66 GiB) | Normal |
| 1 TiB | 512 GiB | Bigalloc 1 MiB |
| 1 PiB | 16 TiB - 4 KiB | Normal |
| 1 PiB | 16 TiB - 1 MiB | Bigalloc 1 MiB |

All 13 successful cases preserved physical mappings, file size, allocation
counts, extent count, and tree depth. Every target data-block recipe remained
GENERATED. Sampled file reads changed from zeroes to the expected generated
contents; fsck passed and verification survived unmount/remount. Complete
target-recipe scans were compared at three checkpoints; data checks were
distributed samples, not a full 16 TiB file scan.

For the two **1 PiB filesystem / nearly 16 TiB file** cases:

| Geometry | File preallocation | Internal metadata conversion | Whole materialize command |
|---|---:|---:|---:|
| Normal | 22.498151 s | 4.744710 s | 93.160665 s |
| Bigalloc 1 MiB | 12.295153 s | 1.777590 s | 5.144559 s |

Whole-command time includes the mandatory fsck preflight, inventory, and reports.
It must not be presented as the internal conversion time, or as data-write
bandwidth. The later offline runs are separate from the original capacity
table; they do not replace its format/check timings.
These historical timings predate the new mandatory recipe prechecks and
backend-definition binding; current commands perform that additional work.

After the large file experiment, backing + map charges totaled **7.534 GiB**
normal and **35.207 MiB** bigalloc, including filesystem setup and preallocation.
Conversion itself added no backing/map allocation. The bigalloc outer XFS
container nevertheless grew by **311296 bytes (304 KiB)**, so zero inner-file
growth is not a claim of zero host growth. Reports/manifests outside the
container are excluded from device-storage accounting.

A near-full **1038013693952-byte (~966.7 GiB)** file on a 1 TiB bigalloc device
provides a useful rejected case. mke2fs had cleared the final 64 KiB to ZERO,
and the allocation included those blocks. The **test harness** stopped before
conversion because its all-GENERATED dataset prerequisite was not satisfied.
The current C++ materializer now enforces this prerequisite itself; the harness
still checks it independently. The separate historical 512 GiB control passed
without resetting recipes. Neither component silently changes underlying
contents to manufacture a successful GENERATED result.

Another retained attempt exposed a counter-checking mistake: aggregate device
read counters include metadata reads. The collector was corrected and the normal
PiB case rerun successfully. The evidence keeps all **17 attempts: 13 successes
and four failed attempts/diagnoses**, rather than publishing only the clean runs.
The 4 PiB result belongs to capacity testing, not offline file conversion.

## Dictionaries: controlling the content class

The generator avoids the trivial all-zero case, but some experiments need more
deliberate repetition or content classes. Dictionary recipes can draw from text
corpora, already compressed content, repetitive binary structures, or
application-specific test material. These are capabilities, not benchmarked
workloads.

For device LBA N and a dictionary containing K registered full blocks, the read
offset is `(N % K) * device_block_size`. It is based on device LBA, not the
assignment's starting offset or the file's logical offset. Up to 248 dictionary
files can be registered; trailing partial blocks are ignored. Keep the sources
unchanged and available: registration does not copy them.

Assignments and dictionary changes require the procedural backend to be stopped.
They are block-level operations, not a filesystem-aware way to select file
contents. Filesystem metadata must not be reassigned. Changing recipes beneath
UNWRITTEN extents would still leave file reads as zero.

## Limitations

**Experimental, synthetic data only, disposable filesystems only. Never run the
offline tool on filesystems holding real data.** WRITTEN blocks can contain data
from deleted files; bypassing the default recipe refusal can expose that stale
data. Dictionary recipes require explicit opt-in; ZERO is not generated data.

Cheap to present or materialize does not mean cheap to store arbitrary writes,
cheap to use every recipe, or cheap to process every byte. These are separate
dimensions of scale.

### A filesystem is not one file

For the tested 4 KiB, extent-based ext4 geometry:

```text
maximum logical blocks = 2^32 - 1
filesystem block size  = 4096 bytes
maximum file size      = (2^32 - 1) * 4096 = 16 TiB - 4 KiB
```

This comes from the extent format's 32-bit file-logical block addressing and
the kernel's maximum-size calculation. `64bit` increases filesystem capacity,
not that field. Bigalloc changes allocation granularity, not an individual
file's logical address space.

A 1 PiB ext4 filesystem can contain many large files; it cannot contain one
1 PiB regular file in this geometry. "PiB materialization" here means a PiB
device/filesystem containing files subject to that limit. For the bigalloc
experiments, the harness selected file sizes aligned to the filesystem's cluster
size, so the largest tested file was 16 TiB - 1 MiB. The materializer separately
requires the file's extent mappings to cover the file exactly through EOF and
enforces its supported bigalloc alignment constraints. Unaligned bigalloc files
were not tested; this is not a different ext4 addressing limit.

Other supported block/page configurations can permit approximately 256 TiB
files with 64 KiB filesystem blocks. That configuration was **not validated**
here. This offline tool currently requires 4 KiB filesystem blocks and pages.
See the [kernel size calculation](https://github.com/torvalds/linux/blob/v6.8/fs/ext4/super.c)
and [ext4 block limits](https://docs.kernel.org/filesystems/ext4/blocks.html).

### Recipe-map cost

The current format has one byte per device block. At 4 KiB:

```text
1 PiB / 4 KiB = 2^50 / 2^12 = 2^38 device blocks
recipe map apparent size   = 2^38 bytes = 256 GiB
```

GENERATED holes make the untouched map almost free. ZERO, WRITTEN, and DICTIONARY
are nonzero bytes, however, and explicit assignments physically represent those
bytes. Filling a whole PiB device with nonzero recipes could consume roughly
**256 GiB just for the map** on an uncompressed host filesystem.
That is a consequence of the format, **not a measured allocation result**.
The owned test containers had approximately 160 GiB capacity, with allocation
guards; this whole-device case could not safely fit and was not exercised.

A tiny dictionary corpus can supply a huge dataset, but the nonzero recipe map
can dominate its storage cost. The byte map is an intentional simplicity tradeoff:
constant-time addressing, naturally sparse GENERATED regions, direct inspection,
and straightforward validation. One byte per block keeps the implementation
easy to understand and aligned with the conceptual model. A future run-length,
extent, or compressed recipe representation could reduce dense nonzero-map cost
at the expense of simplicity. None is implemented here.

### Real writes and real metadata

**An actual write consumes actual backing storage.** WRITTEN contents live in
the sparse backing file; this device does not compress arbitrary writes.
Reclamation depends on the host filesystem, so even discarded data can retain
physical allocation.

Filesystem metadata also remains real. PiB practicality depended on explicit
inode density, lazy initialization, `64bit`, block-group geometry, and bigalloc
where applicable. Default inode density, long-lived background initialization,
and dense file populations were not characterized. Formatting, mounting, and
fsck still have costs, as the measured tables show.

The backing host has its own limits. A native 4 KiB ext4 filesystem cannot hold
a single 1 PiB sparse backing file merely because the device can expose that
capacity. The experiments used XFS to host those enormous apparent files.
The engine's signed-offset ceiling is near **8 EiB**, an implementation/address
ceiling, not a tested device capacity.

### Extents and processing

The offline tool caps its inventory at **2,000,000 on-disk extents**. Conversion
cost is expected to track extent count and tree complexity much more strongly
than apparent file size. Memory and manifests also grow with extent count; global
filesystem integrity checks have their own geometry-dependent cost. A fragmented
file can become expensive or reach the tool's limit well below 16 TiB.

**Cheap to materialize does not mean cheap to process.** A compressor,
deduplicator, backup scanner, checksum utility, antivirus scanner, or data mover
still performs work proportional to the bytes it actually reads and processes.
Generation, memory bandwidth, block I/O, filesystem work, and application costs
have not disappeared. The current single synchronous queue is deliberately
unoptimized; its throughput is not a ceiling for ublk or this architecture.

| Dimension | Current boundary / implication |
|---|---|
| Device capacity | Tested through 4 PiB; absolute maximum not established |
| ext4 filesystem capacity | Normal through 1 PiB; documented bigalloc through 4 PiB |
| Individual ext4 file | 16 TiB - 4 KiB with tested 4 KiB extent geometry |
| Offline conversion | Nearly 16 TiB files on 1 PiB filesystems; not a PiB file |
| GENERATED recipe map | Sparse and cheap until metadata/modifications allocate pages |
| Nonzero recipe map | Can approach one physical byte per logical device block |
| Actual writes | Consume real backing storage |
| Metadata | Inodes, groups, journals, mount and fsck impose real costs |
| Fragmentation | Current materializer inventory cap: 2 million extents |
| Processing the dataset | Work remains proportional to bytes processed |
| Backing host | Must represent the sparse backing/map files themselves |
| Driver throughput | One synchronous queue; intentionally unoptimized |
| Engine addressing | Near 8 EiB implementation ceiling; not a tested capacity |

### Scope

This is not production storage or a general-purpose filesystem virtualizer.
There is no device journal, transactional crash recovery, resize, compression,
deduplication, or remote backing. Ext4 still has its own filesystem journal.
Offline materialization is experimental metadata manipulation, with no
crash-atomic transaction or rollback; no mounted ext4 SetValidData equivalent
is claimed. Bigalloc's upstream experimental warning remains relevant.

Capacity observations are not performance guarantees. Generated contents are
deterministic SplitMix64-based test bytes: incompressible to general-purpose
compressors (gzip/zstd/xz) in the [measured demo](#end-to-end-zero-file-to-generated-file),
but not cryptographic randomness,
guaranteed globally unique data, or demonstrated adversarial dedup resistance.
Synthetic contents are useful only where they are sufficient; they do not
substitute for a representative real-world corpus.

## Build and try a small device

### Prerequisites and build

Use Linux with `CONFIG_BLK_DEV_UBLK`, `/dev/ublk-control`, and permitted io_uring.
Upstream ublk first shipped in Linux 6.0; this adapter uses that privileged
baseline API by default, not later optional zero-copy or unprivileged features.
Opt-in recovery additionally requires the kernel's user-recovery/reissue flags.
See the [libublksrv compatibility audit](docs/kernel-and-discard-notes.md#kernel-floor).
**Tested kernel:** `6.8.0-147-generic`, Ubuntu 24.04.5, separately from that
source-derived minimum.
The tested WSL2 kernel lacked ublk support: compilation and ordinary tests
worked there, but actual block-device experiments ran on a ublk-enabled Linux VM.
Root is required for device exposure and privileged tests. Prefer native Linux
storage with sparse-file/hole-punch support for experiment data.

Build dependencies are CMake 3.20+, a C++20 compiler, pkg-config, liburing 2.2+,
and libublksrv 1.9+. Python 3.9+, e2fsprogs, and util-linux provide tests and
filesystem utilities. `libext2fs-dev` enables the optional offline tool.

```sh
sudo apt-get install build-essential cmake ninja-build pkg-config liburing-dev \
    python3 e2fsprogs util-linux libext2fs-dev
# Install a libublksrv development package providing version 1.9+, or use below.
```

<details>
<summary>Building dependencies: private libublksrv v1.9</summary>

With Git, Autoconf, Automake, Libtool and Make available, pin upstream v1.9 to
commit `6d0d922614ec18e6f2b5d476af8d540a1d9c1de8` and install privately:

```sh
set -eu
prefix=/opt/genblock-deps/ublksrv-v1.9
git clone --depth 1 --branch v1.9 https://github.com/ublk-org/ublksrv.git
cd ublksrv
test "$(git rev-parse HEAD)" = 6d0d922614ec18e6f2b5d476af8d540a1d9c1de8
autoreconf -fi
./configure --prefix="$prefix" --libdir="$prefix/lib" \
    --without-libnfs --without-libiscsi --without-gnutls
make -C lib -j2
sudo make -C lib install LDCONFIG=true
sudo make -C include install
sudo make install-pkgconfigDATA
export PKG_CONFIG_PATH="$prefix/lib/pkgconfig${PKG_CONFIG_PATH:+:$PKG_CONFIG_PATH}"
export LD_LIBRARY_PATH="$prefix/lib${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}"
pkg-config --modversion ublksrv
cd ..
```

Keep those environment variables for the genblock build and tests below.
`LDCONFIG=true` disables upstream's linker-cache install hook.
No global linker configuration or cache update is needed.

</details>

From this repository:

```sh
cmake -S . -B build -G Ninja -DCMAKE_BUILD_TYPE=Release
cmake --build build
ctest --test-dir build --output-on-failure
```

Default tests do not require root. They cover the engine, CLI, collectors,
preallocation tool, and optional offline image fixtures. Image tests skip
clearly if required utilities or loop-inspection permissions are unavailable.
With a non-default library prefix, set `PKG_CONFIG_PATH` appropriately when
configuring. CMake handles libublksrv v1.9's omitted include/library flags.

`-DGENBLOCK_WITH_UBLK=OFF` permits engine-only builds; `start`/`stop` then fail
clearly. Missing libext2fs disables only the optional executable;
`-DGENBLOCK_WITH_EXT2FS=OFF` explicitly omits it.

### Self-contained volume directories (v0.2)

The existing `create CONFIG ...` command still writes the v0.1-compatible
`genblock 1` format with absolute paths. Opt into the new directory layout:

```sh
mkdir volumes
./build/genblock create volumes/demo 268435456 --directory --seed 42 \
    --id b4466885-5a14-5f80-baad-181bdaea2b43
./build/genblock info volumes/demo
mv volumes/demo volumes/renamed     # offline: stop the backend before moving
./build/genblock info volumes/renamed
./build/genblock delete volumes/renamed
./build/genblock sweep volumes
```

Each directory contains `volume.conf`, `data`, and `map`. The `genblock 2` config
stores a UUID plus relative paths, so an offline move preserves generated,
written, zeroed and dictionary contents without editing the config. Commands
accept either the directory or its `volume.conf`; v0.1 binaries cannot open
version 2. There is no trailer or change to generator/seed semantics:
`--seed` still overrides the random default and is persisted in the config.

Omit `--id` for a random v4 UUID, or supply a UUID in
`xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx` hexadecimal form (either case).
Caller-supplied UUID versions are not restricted. The ID is independent of the
seed; it lets a caller recognize a retried request, but does not make `create`
silently succeed on an existing destination. Existing names are never replaced,
even for the same ID. Inspect them before deciding how to retry.

Creation synchronizes the files and a sibling `<name>.tmp-<UUID>` directory
before publishing it with a no-replace rename and synchronizing the parent.
Deletion requires an inactive volume, renames it to
`<name>.deleting-<UUID>`, synchronizes the parent, then removes its contents.
`sweep ROOT` removes recognized leftovers only after obtaining nonblocking
locks; locked entries are reported as **in progress** and left alone. Unknown
contents and symlinks are reported, not deleted. Use a dedicated managed root:
the `.tmp-` and `.deleting-` namespaces are reserved, including empty
owner-private lifecycle directories. Do not put unrelated files there or edit
volumes concurrently outside these advisory locks.

**v0.2 dictionary limitation:** dictionary paths must resolve inside the volume
directory, including through symlinks. Registration does not copy an external
file. Place immutable dictionary files inside the volume before registering
them; their references are persisted relative to the config. Directory deletion
also removes registered dictionary files, but refuses unexpected contents.
Legacy absolute-path dictionaries retain their existing behavior.

These are namespace/directory lifecycle guarantees, not transactional data
writes or ublk user recovery. Tests terminate processes at 24 create/delete
boundaries; they do not simulate storage-cache loss or establish power-failure
qualification. See [the format and durability details](docs/design.md).
The CSI node plugin separately checks the backing mount and implements the
process/pod recovery lifecycle described in [its README](csi/README.md).

### Machine-readable inspection

`genblock inspect VOLUME_DIRECTORY` emits one JSON object and no progress text.
It also accepts a legacy config path or a directory containing a legacy
`volume.conf`. It opens the definition read-only, including while its backend
holds the Engine locks. Missing/corrupt configs or incorrectly sized primary
files produce a nonzero exit, an error on stderr, and no JSON.

```json
{
  "format_version": 2,
  "volume_id": "b4466885-5a14-5f80-baad-181bdaea2b43",
  "seed": 42,
  "block_size": 4096,
  "block_count": 65536,
  "size_bytes": 268435456,
  "generator": "splitmix64-v1",
  "attached": false
}
```

Version 1 has `"volume_id": null`. Integers are exact unsigned decimal values;
consumers must preserve 64-bit precision, particularly for seeds. `attached`
is `true` when a live ublk device's server holds the definition's three primary
inodes, `false` when the visible device inventory excludes that, and `null`
when permissions, process visibility or an engine-only build prevent a
determination. This is a point-in-time observation, not an ownership lock,
transactional snapshot or data-integrity scan.

### End-to-end: zero file to generated file

After building, run this single supported workflow on a ublk-enabled Linux host.
It creates and owns its disposable device; do not supply an existing device:

```sh
sudo apt-get install gzip zstd xz-utils
sudo python3 tests/ext4_offline_integration.py --run \
    --binary build/genblock --materializer build/procedural-ext4-materialize \
    --storage /var/tmp --results /var/tmp/genblock-demo-results --demo
```

The results directory must not already exist. The workflow uses a **1 GiB device,
64 MiB file, normal 4 KiB ext4, not bigalloc**. It preallocates, scans the entire
file for zeroes and measures compression, cleanly unmounts, runs the tool's
GENERATED-only recipe precheck and offline conversion, runs `e2fsck -fn`,
remounts, measures compression again, verifies independent seed/LBA samples,
and repeats remount/read checks before teardown. Size, physical mappings,
allocation and complete target recipe scans must remain unchanged.

Real output from the original ublk-enabled validation machine
([transcript and full evidence](tests/results/article-update/demo)):

```text
normal ext4: device=1073741824 bytes; file=67108864 bytes
before: all_zero=true; gzip=65150; zstd=2119; xz=9896 bytes
after: all_zero=false; gzip=67119122; zstd=67110413; xz=67112252 bytes
recipe precheck: {'0': 16384} (0=GENERATED)
e2fsck -fn: passed before/after/final; remount and repeated read verification: passed
file size, physical mappings, allocation and target recipes: unchanged
owned device shutdown and cleanup: passed
```

These are real full-stream compressor output sizes, not estimates. Compression
commands, versions, SHA-256 values, timings, manifests and sample checks are in
the evidence. The generated stream did not shrink with these gzip/zstd/xz runs;
that does not make it cryptographic randomness or prove adversarial dedup
resistance. The demo deliberately refuses larger/custom geometries, so it cannot
accidentally send a multi-terabyte file through three compressors.

### A 256 MiB example

<details>
<summary>Show device creation, ordinary ext4 file I/O, and cleanup</summary>

Use a new directory; `create` refuses existing files. CLI capacities are decimal
bytes, and management ranges use **device logical blocks**, not bytes or sectors.
Device block sizes are powers of two from 512 to 4096, defaulting to 4096.

```sh
mkdir demo
./build/genblock create demo/disk.conf 268435456 --block-size 4096 --seed 42
./build/genblock info demo/disk.conf
du -h demo/disk.conf.data demo/disk.conf.map
sudo modprobe ublk_drv                 # only if the driver is modular
sudo ./build/genblock start demo/disk.conf
```

`start` stays in the foreground and prints its allocated `/dev/ublkbN`.
In another terminal, use **exactly that device**, never a guessed unused device:

```sh
set -e
DEV=/dev/ublkbN                       # replace N with the printed number
ID=${DEV#/dev/ublkb}
MNT=/mnt/genblock-demo
test -b "$DEV"
sudo mkdir "$MNT"                     # refuses an existing directory
sudo mkfs.ext4 -F "$DEV"
sudo mount -t ext4 "$DEV" "$MNT"
printf 'hello from ext4\n' | sudo tee "$MNT/hello"
sudo cat "$MNT/hello"
sudo umount "$MNT"
sudo ./build/genblock stop "$ID"
sudo rmdir "$MNT"
rm -- demo/disk.conf demo/disk.conf.data demo/disk.conf.map
rmdir -- demo
```

This writes a small real file: its contents use WRITTEN backing blocks.
Preallocated generated-content files require the separate offline workflow,
not this hello-file example. Unmount and close users before stopping; orderly
shutdown drains requests and flushes files. Do not delete a definition after a
failed stop. See `./build/genblock --help` for block-level commands.

</details>

### Privileged tests and larger experiments

Opt in explicitly; each test creates and formats its own disposable device:

```sh
cmake -S . -B build -DGENBLOCK_PRIVILEGED_TESTS=ON
cmake --build build
sudo ctest --test-dir build -L privileged --output-on-failure
```

Missing root, ublk, or required utilities produces a clear skip; operational
failures are not silently skipped. The article update passed all **10 CTest
entries** on the original real Linux machine, including **40 image-test methods**,
the ublk/preallocation/offline tests and actual WRITTEN/ZERO recipe fixtures
([new evidence](tests/results/article-update)). The older recorded validation
passed eight entries and 36 image methods; its release and ASan/UBSan ordinary
suites also passed. These records are evidence for the tested versions, not a claim
that every host supports the experiments.

For exact large-scale commands, safety checks, timing methods, and raw evidence,
follow the experiment documents below rather than scaling the demo blindly.

## Opt-in process recovery

The default `start` behavior is unchanged: SIGINT/SIGTERM drains requests,
flushes the backing files and deletes the device. User recovery is opt-in and
requires a **genblock 2 volume directory**, libublksrv 1.9, and a kernel exposing
`UBLK_F_USER_RECOVERY` and `UBLK_F_USER_RECOVERY_REISSUE`:

```sh
./build/genblock create example-volume 16777216 --directory --seed 42
sudo ./build/genblock start example-volume --recoverable
# After that server exits abruptly, reattach to its SAME kernel device:
sudo ./build/genblock recover --volume example-volume
```

Both server commands run in the foreground and print the device path only after
the runtime record is durable. `--recoverable` enables both flags at creation;
it cannot retrofit a device created without them. The kernel preserves the
device and ID when the process dies. Pending requests, including requests already
issued to the old server, wait and are replayed after recovery. Repeating the
same write, discard (GENERATED) or write-zeroes (ZERO) is logically idempotent.
This does not add atomic writes or ordering guarantees for overlapping requests.
See the kernel's [user recovery description](https://github.com/torvalds/linux/blob/v6.8/Documentation/block/ublk.rst#control-plane).

The reserved `.genblock-runtime` record contains the volume UUID, device ID,
server PID and device parameters. It is published with file fsync, atomic rename
and directory fsync. Recovery holds the Engine's exclusive config/data/map locks
and directory lifetime lock, and refuses live devices, missing/corrupt records,
UUID/PID/parameter mismatches, or devices without recovery enabled. Boot ID and kernel `diskseq`
also prevent confusing a reused device number with the original device.
A pending PID in the record covers a process exit on either side of END_RECOVERY;
it is cleared after the new server PID is committed. Do not edit or copy records
between volumes. A second `start` refuses an existing record.

SIGTERM still **stops and deletes** a recoverable device by default. To explicitly
detach instead, add `--detach-on-signal` to `start --recoverable` or `recover`.
SIGINT/SIGTERM then flushes at an engine request boundary and exits without
STOP/DEL; the device waits for a new server. This is not background daemonization.
Unmount and close applications before an orderly stop.

To abandon recovery, first confirm the exact volume directory, then run:

```sh
sudo ./build/genblock stop --volume example-volume
```

This validates the waiting device's record, stops/deletes it, and removes the
record. Already-pending I/O fails with EIO/ENODEV rather than short data. Close
application descriptors after their I/O fails: final kernel deletion can wait
for those references. Linux can return EOF for **subsequent** reads on a held
descriptor after device removal; deletion is not an all-future-I/O error mode.
After a successful orderly stop, normal volume deletion works again.

To keep a verified device present but fail all pending and subsequent queued
I/O, recover it with `--fail-io` instead:

```sh
sudo ./build/genblock recover --volume example-volume --fail-io
```

The replacement runs the same identity checks and queue/recovery handshake,
then answers every operation with EIO without invoking the storage engine.
Orderly stop still deletes the device. This is a userspace server mode, not the
unsupported kernel FAIL_IO flag. Standalone operators must select `--fail-io`
again after another server exit; CSI persists its terminal error in `.csi-state`
and automatically keeps using fail mode until unstage. Recovery setup errors
preserve the device rather than silently deleting it.

**Limits:** Linux 6.8 has no `UBLK_F_USER_RECOVERY_FAIL_IO` fail-fast mode. Without
a recovery server or explicit operator action, pending I/O can wait indefinitely.
Recovery covers **process exit**, not reboot or power loss. Devices created
before this change (or without `--recoverable`) cannot be recovered. An intact
runtime record is required: a crash before initial record publication can leave
an allocation requiring operator inspection/cleanup; recovery never guesses its
identity. Recovery timings come from a nested-virtualization environment, not
performance claims. An additional early recovery-setup crash boundary can
require operator action on the tested kernel; see the [CSI limits](csi/README.md#process-and-plugin-pod-recovery).

`recover --volume DIR --restart-if-missing` additionally reconciles stale runtime
records under the volume lock. After validating the UUID/volume parameters, a
missing allocation, a record from an earlier boot, or a reused device ID permits
discarding the stale record and starting a fresh device. The foreign allocation
is never adopted or deleted. Plain `recover` remains strict and never does this.
This is not recovery of a kernel device across reboot, and makes no power-loss
or unflushed-data guarantee.

The privileged `ublk_recovery` CTest uses a separate, non-installed adapter with
post-apply/pre-ack failure gates. It verifies checksummed 4 KiB blocks, pending
write/discard/write-zeroes replay, twenty crash/recover cycles, refusals and
concurrent recovery, SIGTERM/detach, interrupted recovery setup, pending/later
EIO in fail mode, and pending-I/O errors on operator deletion.
The installed binary contains no failure gates.

## Reading the repository

The implementation keeps GENERATED, WRITTEN, ZERO, DICTIONARY, UNWRITTEN, and
INITIALIZED visible in the code. Small interfaces and direct state transitions
make it possible to move between the explanation, design, implementation, tests,
and evidence without decoding a framework.

| Path | What to look for |
|---|---|
| [`src/engine.cpp`](src/engine.cpp), [`include/genblock/`](include/genblock/) | Recipes, generator, sparse storage, dictionary addressing and persistence |
| [`src/volume.cpp`](src/volume.cpp) | Version-2 UUIDs, atomic directory publication/deletion, and locked sweep |
| [`src/request.cpp`](src/request.cpp), [`src/ublk.cpp`](src/ublk.cpp) | Sector normalization and the Linux ublk data path |
| [`src/main.cpp`](src/main.cpp) | Creation, inspection and offline block-management commands |
| [`tools/preallocate-file.py`](tools/preallocate-file.py) | Small, non-bulk-writing preallocation wrapper |
| [`tools/ext4_materialize.cpp`](tools/ext4_materialize.cpp) | Guarded offline libext2fs metadata transition |
| [`docs/design.md`](docs/design.md) | Exact on-disk format, state machine and durability boundaries |
| [`docs/ext4-capacity-testing.md`](docs/ext4-capacity-testing.md) | Filesystem capacity ladder, geometry, timings and allocation |
| [`docs/ext4-large-file-materialization.md`](docs/ext4-large-file-materialization.md) | Earlier supported-interface investigation: holes, fallocate, zero reads |
| [`docs/ext4-offline-materialization.md`](docs/ext4-offline-materialization.md) | Offline eligibility, I/O guards, failure model and library licensing |
| [`docs/ext4-materialization-testing.md`](docs/ext4-materialization-testing.md) | Completed offline file ladder, PiB filesystem cases and reproduction |
| [`tests/`](tests/), [`tests/results/`](tests/results/) | Correctness/integration tests and sanitized measured evidence |

## License and author

**genblock source code is licensed under the [MIT License](LICENSE).** It uses
separately installed dependencies, including libublksrv, liburing, libext2fs, and
libcom_err, each of which remains subject to its own license. The optional ext4
materialization tool links against libext2fs; see the
[libext2fs licensing note](docs/ext4-offline-materialization.md#licensing)
if you plan to redistribute compiled binaries. No third-party library source is
vendored in this repository.

Nandu Kirubanandan -- [knandu](https://github.com/knandu)
&lt;knandu@live.com&gt;.
