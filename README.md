# genblock

An experimental Linux userspace block device with enormous **logical** capacity
and sparse physical storage. Built in straightforward C++20 on
[ublk/libublksrv](https://github.com/ublk-org/ublksrv).

Untouched blocks produce stable pseudorandom-looking bytes derived from a saved
device seed and their logical block number. Only genuinely written blocks need
backing data. A sparse map stores **one byte per logical block**: unwritten map
holes naturally select generated contents.

This is useful for experimenting with huge filesystems and storage systems:
generated data is much less trivially compressible or deduplicable than zeroes.
Dictionary files can instead provide deliberately repetitive, textual, binary,
or already-compressed content. Metadata and materialized data still consume real
storage; this does not turn ordinary file writes into free storage.

```text
filesystem
    |
/dev/ublkbN
    |
   ublk
    |
userspace backend
    |
    +-- state 0 --> deterministic generator
    +-- state 1 --> sparse backing file
    +-- state 2 --> zeroes
    +-- state 8+ -> dictionary files
```

**DISCARD returns blocks to GENERATED, not zero. WRITE_ZEROES remembers ZERO.**
Do not assume trimmed blocks read as zero. Allocation in the backing file never
determines logical contents; the map does.

**Experimental: do not store important data here.** There is no journal,
transactional crash recovery, or production performance guarantee.

## Requirements and build

* Linux, normally 6.0+ with `CONFIG_BLK_DEV_UBLK=y` or `m`; load `ublk_drv`
  if modular. `/dev/ublk-control` must exist. io_uring must be enabled and
  permitted by the environment.
* Root for the initial adapter and privileged filesystem tests. Containers
  need host kernel support, device access, and suitable privileges.
* CMake 3.20+, C++20 compiler (tested with GCC 13), pkg-config, liburing 2.2+,
  and **libublksrv 1.9+** headers/library/pkg-config metadata.
* Python 3.9+ for CLI/integration tests. `e2fsprogs` and `util-linux` for the
  optional ext4 integration test.
* A host filesystem supporting large sparse files. Hole punching is best
  effort: logical correctness does not require it, but failed punching leaves
  stale physical allocations. Prefer a native Linux filesystem over a
  Windows-mounted directory in WSL.

On Ubuntu/Debian:

```sh
sudo apt-get install build-essential cmake ninja-build pkg-config liburing-dev \
    python3 e2fsprogs util-linux
```

Use your distribution's libublksrv development package if it provides version
1.9+. On distributions without one (including Ubuntu 24.04), install the
upstream library; it is not vendored in this repository:

```sh
sudo apt-get install git autoconf automake libtool
git clone --depth 1 --branch v1.9 https://github.com/ublk-org/ublksrv.git
cd ublksrv
autoreconf -fi
./configure --without-libnfs --without-libiscsi --without-gnutls
make -C lib -j2
sudo make -C lib install
sudo make -C include install
sudo make install-pkgconfigDATA
sudo ldconfig
cd ..
```

Build from this repository:

```sh
cmake -S . -B build -G Ninja -DCMAKE_BUILD_TYPE=Release
cmake --build build
ctest --test-dir build --output-on-failure
```

For a non-default libublksrv installation, set `PKG_CONFIG_PATH` to its
`lib/pkgconfig` directory when configuring. CMake uses the package's declared
include and library directories, even though upstream v1.9 omits their flags
from its pkg-config file.

The default build includes the actual ublk adapter; missing libublksrv is a
configuration error. `-DGENBLOCK_WITH_UBLK=OFF` explicitly builds an engine-only
CLI for machines without the library; `start` and `stop` then report an error.

## Basic usage

Numbers are unsigned decimal. Capacity is in bytes, rounded down to block size.
All management ranges use **logical block numbers**, never bytes or sectors.
Block sizes are powers of two from 512 through 4096; the default is 4096.

```sh
mkdir -p demo
# 256 MiB logical device, 65,536 map bytes, no initialized backing blocks.
./build/genblock create demo/disk.conf 268435456 --block-size 4096 --seed 42
./build/genblock info demo/disk.conf
du -h demo/disk.conf.data demo/disk.conf.map

# Seed, paths, and geometry persist in disk.conf; --seed is otherwise random.
# Optional --data PATH and --map PATH override the default config-name suffixes.
./build/genblock read demo/disk.conf 32 demo/generated.bin
./build/genblock assign demo/disk.conf 32 1 zero
./build/genblock read demo/disk.conf 32 demo/zero.bin
./build/genblock assign demo/disk.conf 32 1 generated
./build/genblock read demo/disk.conf 32 demo/generated-again.bin
cmp demo/generated.bin demo/generated-again.bin

# A one-block write materializes it; read outputs must be new files.
./build/genblock write demo/disk.conf 32 demo/generated.bin

# Dictionary must contain at least one full device block.
./build/genblock dictionary-add demo/disk.conf demo/generated.bin
./build/genblock assign demo/disk.conf 100 20 dictionary 0
```

Dictionary registration saves its path and full-block count. A trailing partial
block is ignored, without modifying the source. Addressing uses
`logical_block_number % registered_block_count`, not the offset within the
assigned range. Future source growth is ignored. Keep dictionary files unchanged
and available: editing their contents edits logical device contents; truncation
or removal fails loudly. Indices are append-only, 0 through 247.

Attach in the foreground:

```sh
sudo modprobe ublk_drv   # only needed if built as a module
sudo ./build/genblock start demo/disk.conf
# Prints its allocated device, for example /dev/ublkb0. Use the actual ID.
```

In another terminal, **only on the new disposable device**:

```sh
sudo mkfs.ext4 -F /dev/ublkb0
sudo mkdir -p /mnt/genblock-demo
sudo mount /dev/ublkb0 /mnt/genblock-demo
echo hello | sudo tee /mnt/genblock-demo/hello
sudo cat /mnt/genblock-demo/hello
sudo umount /mnt/genblock-demo
sudo ./build/genblock stop 0
```

Unmount and close users first. `stop` checks genblock runtime metadata before
stopping the requested device; the foreground backend drains the queue, flushes
its files, and deletes the device. SIGINT/SIGTERM also request orderly shutdown.
Management commands take exclusive advisory locks and are **offline only**:
stop the device before changing dictionaries or assigning ranges. No live
management service is implemented.

### Huge logical datasets: important filesystem caveat

At 4096 bytes/block, a 1 PiB device has a **256 GiB logical map**, which can be
almost entirely holes. Its sparse data file still has a 1 PiB logical length.
Your **host** filesystem must allow files of that size: common ext4 hosts with
4 KiB blocks have a roughly 16 TiB per-file limit. Choose an appropriately
configured filesystem such as XFS when experimenting beyond host limits.
Creation fails if `ftruncate` cannot represent the requested capacity.

The [measured ext4 capacity experiment](docs/ext4-capacity-testing.md) mounted,
wrote/read, remounted, and checked a **1 PiB filesystem with 4 KiB blocks**.
With explicit lazy initialization and a large-file inode policy, normal ext4
formatted in 98.11 seconds using 6.524 GiB of backing/map allocation;
1 MiB bigalloc formatted in 0.42 seconds using 26.320 MiB.
Bigalloc also passed at 4 PiB. These are controlled experimental configurations,
not default-format or production-safety claims.

Formatting the virtual disk and writing filesystem metadata consumes storage.
A large sparse file inside the mounted filesystem normally reads as zero:
the filesystem does not issue reads for its holes, so those holes **do not**
expose generated device data. Merely running `truncate` inside ext4/XFS will
not create a pseudorandom dataset. Experiments requiring generated bytes in
allocated file extents need initialized extents, not just preallocation.

See [large-file materialization](docs/ext4-large-file-materialization.md) for
the reusable `tools/materialize-file.py` tool, measured ext4 preallocation
costs, unwritten zero-read behavior, and the tested SetValidData boundary.

### Experimental offline ext4 materialization

The optional `procedural-ext4-materialize` tool converts fully allocated
unwritten extents into initialized extents without writing the file's data
blocks. Subsequent ordinary ext4 reads expose the existing contents associated
with the same physical device blocks, including stable GENERATED data.
It operates through the unmounted block device, not backing/map files.
**Offline-only, no rollback, disposable test filesystems only.** This is not
a supported Linux SetValidData implementation.

Install `libext2fs-dev` to enable the optional build; use
`-DGENBLOCK_WITH_EXT2FS=OFF` to omit it. See the
[design and safety model](docs/ext4-offline-materialization.md) and
[commands, measurements, and limitations](docs/ext4-materialization-testing.md).

## Tests and validation status

`ctest` normally runs engine, CLI, capacity-collector, file-allocation, and
optional offline-image tests without root. Image tests skip clearly if
e2fsprogs utilities or permissions to inspect active loop bindings are missing.
Engine tests cover
states 0/1/2/8/9, generated restart stability and a fixed generator vector,
backing authority, discard/zero distinction, dictionary wraparound and growth,
large sparse defaults, map chunk boundaries, invalid states/ranges, exclusive
locks, failed backing-write ordering, and 512/4096-byte request normalization.
CLI tests exercise commands and reopening in separate processes.

Opt in to the test that creates and formats **its own** 256 MiB ublk device:

```sh
cmake -S . -B build -DGENBLOCK_PRIVILEGED_TESTS=ON
cmake --build build
sudo ctest --test-dir build -R ublk_integration --output-on-failure -V
```

It tests stable reads, writes, flush, discard, write-zeroes, ext4 formatting,
mount/file I/O/unmount, and stop/delete. It returns CTest's skip status if root,
`/dev/ublk-control`, or required utilities are unavailable. Other startup/I/O
failures are failures, not silently skipped tests.

Initial validation was performed under Ubuntu 24.04 in WSL2 with GCC 13,
libublksrv v1.9 and liburing 2.5. The release build passed with `-Werror`; all
seven engine test groups and the CLI test passed. An engine-only debug build
also passed both tests with AddressSanitizer and UndefinedBehaviorSanitizer.
The untouched 1 TiB sparse device had no allocated data/map sectors; a tested
materialized 4 KiB block's backing allocation fell from eight 512-byte sectors
to zero after discard.

WSL2 runs a real Linux kernel, but that kernel had
`CONFIG_BLK_DEV_UBLK` disabled. The adapter was compiled and linked; engine/CLI
tests ran. Actual ublk requests, ext4 formatting, and mounting **were not
validated** there. A WSL2 kernel with ublk enabled can run the integration test
on the same machine after configuring and restarting WSL.

Subsequent validation on an Ubuntu 24.04 x86_64 VM with kernel
`6.8.0-147-generic`, GCC 13, libublksrv v1.9, and liburing 2.5 passed the release
build with `-Werror`, both nonprivileged tests, and the **actual privileged ublk
integration test**. libublksrv was installed in an isolated non-default prefix,
also exercising that build configuration. Stable generated reads, writes,
flush, discard-to-generated, write-zeroes, ext4 formatting, mount/file I/O,
unmount, and stop/delete all passed. The pre/post ublk device inventories
matched. This validates the tested Linux configuration, not arbitrary kernels,
XFS, crash recovery, or production use.

## Limitations and future work

One queue, synchronous per-block I/O, no coalescing, no recovery daemon, no
resize, and no journal. Unflushed operations and in-place WRITTEN overwrites can
be torn after a crash; range operations are not atomic. The 64-bit SplitMix64
generator is for test data, not secrecy, adversarial dedup resistance, or a
proof of globally unique bytes. See [the design](docs/design.md) for exact
generation and persistence semantics.

Next useful steps are XFS guest-filesystem validation, broader workload and
fault-injection testing, and measured request coalescing. No
compression, deduplication, snapshots, or remote backing are included.

## Repository layout and license

`include/genblock/` holds small engine/adapter interfaces; `src/` holds the
engine, sector boundary, CLI, and ublk implementation. `tests/` contains engine,
CLI, opt-in integration tests, and the explicitly privileged single-case
`ext4_capacity.py` experiment harness. `docs/design.md` documents the on-disk format.
CMake builds and installs `genblock` and, when its dependency is available,
the separate `tools/ext4_materialize.cpp` executable.

MIT licensed; see [LICENSE](LICENSE). libublksrv, liburing, and optional
libext2fs/libcom_err are separately installed dependencies under their own
licenses. See the [libext2fs licensing note](docs/ext4-offline-materialization.md#licensing)
before distributing the optional linked executable. The project has no
employer affiliation.
