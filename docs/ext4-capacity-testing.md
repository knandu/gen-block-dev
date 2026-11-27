# ext4 capacity experiment

## Purpose

Measure whether genblock can cheaply expose and host a usable 1 PiB ext4
filesystem, rather than relying on theoretical ext4 addressing limits.
TiB means 2^40 bytes; PiB means 2^50 bytes.

The earlier privileged integration test used a 256 MiB device. The earlier
1 TiB test verified the sparse block engine, not a mounted 1 TiB filesystem.
This experiment establishes the larger filesystem baseline independently.

**Result:** 1 PiB worked with ordinary 4 KiB ext4 blocks, and also with
4 KiB blocks plus 1 MiB bigalloc clusters. Both mounted, passed exact file
checks across remount, and completed `e2fsck -fn` with exit 0.
Bigalloc reduced the measured 1 PiB format from 98.114 seconds to
0.423 seconds and post-format backing-plus-map allocation from 6.524 GiB
to 26.320 MiB. The largest demonstrated filesystem was **4 PiB with
bigalloc**; an absolute capacity ceiling was not established.

## Environment

Tests ran on a real ublk-enabled Linux kernel, not WSL's unsupported ublk
configuration:

| Component | Recorded configuration |
|---|---|
| OS/kernel | Ubuntu 24.04.5 LTS, x86_64, `6.8.0-147-generic`, modular ublk |
| CPU | 16 virtual CPUs, AMD EPYC 9224 model exposed by the hypervisor |
| Memory | 62 GiB total, approximately 61 GiB available; no swap |
| Tools | mke2fs/mkfs.ext4/e2fsck 1.47.0; GNU time 1.9; xfsprogs 6.6.0 |
| Build | genblock 0.1.0, release GCC 13.3.0 build with `-Werror` |
| Adapter libraries | libublksrv v1.9, commit `6d0d922614ec18e6f2b5d476af8d540a1d9c1de8`; liburing 2.5 |
| Native storage | 499 GiB ext4 partition on a 500 GiB virtual disk, roughly 480 GiB available |
| Primary test storage | 160 GiB sparse XFS loop container, 4 KiB XFS blocks, on the native ext4 partition |

The native ext4 host accepted a 1 TiB sparse backing file but rejected
**exactly 16 TiB** with `File too large`. The primary ladder therefore used
XFS as the backing/map host filesystem, without changing the driver.
Native ext4's smaller per-file limit is distinct from the capacity of the
ext4 filesystem **inside** the virtual device.

The primary ladder was 1 TiB, 16 TiB, 64 TiB, 256 TiB, then 1 PiB with normal
allocation; 1 MiB bigalloc was tested separately at 256 TiB and 1 PiB.
Because the 1 PiB bigalloc run was inexpensive and clean, 2 PiB and 4 PiB
bigalloc probes followed. No larger probes were attempted.

## Methodology

The reusable, explicitly privileged harness is `tests/ext4_capacity.py`.
It creates a unique temporary device definition under caller-selected storage;
it never selects an existing block device. It records results under a new
directory and refuses to overwrite existing results.

Example for one configuration, with a host filesystem that permits the
required sparse file lengths:

```sh
sudo python3 tests/ext4_capacity.py --run \
  --binary ./build/genblock --storage /path/to/suitable/storage \
  --results ./tests/results/ext4/new-1pib-normal \
  --capacity-bytes 1125899906842624 --geometry normal
```

Use `--geometry bigalloc-1m` for the separately labeled 1 MiB cluster experiment.
The device logical block size and ext4 filesystem block size both remain 4096.

Both configurations use the same explicit inode density: one inode per
4 MiB (`-i 4194304`). This is a large-file experiment, **not an untouched
distro-default format**. The recorded configuration has a 16 KiB/inode base
and 32/64 KiB `big`/`huge` profiles; the explicit policy overrides automatic
density selection. It keeps inode counts representable without changing the
allocation geometry being compared.

The normal mkfs command is:

```sh
mkfs.ext4 -F -b 4096 -i 4194304 -O 64bit,meta_bg,^resize_inode \
  -E lazy_itable_init=1,lazy_journal_init=1,nodiscard <device>
```

Bigalloc uses `-O 64bit,meta_bg,^resize_inode,bigalloc -C 1048576`.
Each actual format is preceded by the same command with `-n`; the actual
format adds `-q` to avoid enormous progress logs. Default ext4 features from
the recorded `mke2fs.conf` remain unless explicitly overridden.

Installed mke2fs accepted the exact 1 MiB geometry but warned that clusters
greater than 16 times the block size are considered experimental.
Here the ratio is 256. The warning is preserved in dry-run and mkfs output;
no different cluster size was silently substituted.

`meta_bg` is explicit and `resize_inode` is disabled because those features
are incompatible. Its descriptor placement can increase mount cost; it is
not claimed to be universally preferable. `nodiscard` avoids walking an
already fresh logical device merely to reset it, especially important when
DISCARD means generated data rather than zero. Storage is not assumed prezeroed.

Mounts use `-o noinit_itable`. Installed documentation confirms this defers
background inode-table initialization. It makes allocation checkpoints
repeatable and avoids hiding large background initialization in later stages.
Results therefore do **not** characterize long-lived default mounts that
enable background initialization.

### Timings and resource bounds

GNU `/usr/bin/time -v` separately records each major foreground command,
including device creation/exposure, dry run, mkfs, mount, file write/read,
unmount/remount, read after remount, `e2fsck -fn`, and shutdown.
JSON also records monotonic wall time with subsecond precision.
CPU and maximum RSS refer to the timed foreground command/helper, not the
separately running backend; wall time includes waiting for backend I/O.

The default per-stage time limit is 300 seconds; e2fsck is limited to
180 seconds. GNU `timeout` is inside GNU time, preserving CPU/RSS/exit
evidence on timeout. Tool address space is limited to 48 GiB. A 128 GiB
combined backing/map physical-allocation guard is sampled while commands run.
These are experiment practicality limits, not ext4 architectural limits.

### Allocation and filesystem checks

Checkpoints A through F cover creation, mkfs, first mount, file write,
unmount, and remount/read. G records post-fsck allocation. Each checkpoint
records apparent lengths and physical allocation as `st_blocks * 512`,
with raw `stat`/`du` output. Backing/map files are fsynced before sampling;
that synchronization time is recorded separately from operation timings.
Bounded `filefrag -v` captures sparse extent placement/counts where practical.

The map's expected apparent length is calculated as capacity / device block
size and compared against the actual file length, not hard-coded for 1 PiB.

Every successful format is mounted, inspected with `df -B1 -T` and
`dumpe2fs -h`, and tested using a small known file and a fully written
64 MiB file. Both are verified exactly before and after unmount/remount.
No enormous data file is created. Highest-LBA generated/write/ZERO/DISCARD
behavior and persistence across stop/start are checked **before formatting**,
never against a mounted filesystem.

Output is drained but capped at 64 KiB per command, retaining its beginning
and end plus original output byte count. Cleanup unmounts first, stops only
the recorded owned backend/device, and removes only explicitly created files.
Failed cleanup preserves storage for recovery instead of recursively deleting
through a live mount.

## Capacity results

Times are wall seconds, allocation is binary, and displayed values are rounded.
All primary rows use XFS-hosted backing/map files and the explicit inode/mount
policy above. "Pass" includes mount, known-file writes/reads, unmount/remount,
and all five fsck passes with exit 0, not just successful formatting.

| Size | Geometry | mkfs | mkfs time | First mount | Backing physical after mkfs | Map physical after mkfs | e2fsck time | Result |
|---|---|---|---:|---:|---:|---:|---:|---|
| 1 TiB | 4K normal | Pass | 0.11 | 0.01 | 3.664 MiB | 3.090 MiB | 0.08 | Pass |
| 16 TiB | 4K normal | Pass | 1.67 | 0.15 | 56.371 MiB | 48.297 MiB | 1.20 | Pass |
| 64 TiB | 4K normal | Pass | 7.84 | 0.59 | 224.949 MiB | 192.875 MiB | 4.90 | Pass |
| 256 TiB | 4K normal | Pass | 34.19 | 2.40 | 899.273 MiB | 771.199 MiB | 20.15 | Pass |
| 256 TiB | 4K / bigalloc 1M | Pass | 0.12 | 0.01 | 3.633 MiB | 3.094 MiB | 0.71 | Pass |
| 1 PiB | 4K normal | Pass | 98.11 | 9.79 | 3.512 GiB | 3.012 GiB | 84.64 | Pass |
| 1 PiB | 4K / bigalloc 1M | Pass | 0.42 | 0.04 | 14.180 MiB | 12.141 MiB | 3.15 | Pass |
| 2 PiB | 4K / bigalloc 1M | Pass | 0.82 | 0.07 | 28.234 MiB | 24.195 MiB | 7.46 | Pass |
| 4 PiB | 4K / bigalloc 1M | Pass | 1.78 | 0.14 | 56.340 MiB | 48.301 MiB | 15.95 | Pass |
| 1 TiB, native ext4 host | 4K normal | Pass | 0.56 | 0.01 | 3.660 MiB | 3.086 MiB | 0.08 | Pass/control |
| 16 TiB, native ext4 host | 4K normal proposed | Not reached | - | - | 0; file absent | 0; file absent | - | Creation failed: host sparse-file limit |

The failed native-host command was:

```sh
<genblock> create <case>/disk.conf 17592186044416 \
  --block-size 4096 --seed 42 --data <case>/disk.data --map <case>/disk.map
```

genblock 0.1.0 exited 1 after 0.004633 seconds with:

```text
genblock: ftruncate sparse files (check host filesystem size limits): File too large
```

The failed creation rolled back its files; the failure checkpoint reports zero
allocation and absent backing/map files. Neither ublk exposure nor mkfs ran.
This is a **host filesystem sparse-file limit**, not an ext4 format,
e2fsprogs, block-layer, or driver-addressing limit. The same 16 TiB capacity
worked when the host filesystem was XFS.

### Map size and allocation

The table's block counts and apparent map lengths were calculated from
requested capacity / 4096 and verified against actual file lengths.
Every successful case started with **zero allocated backing and map bytes**.

| Device capacity | Device blocks / apparent map bytes | Apparent map size | Normal map physical after mkfs | Bigalloc 1M map physical after mkfs |
|---|---:|---:|---:|---:|
| 1 TiB | 268435456 | 256 MiB | 3239936 bytes | Not tested |
| 16 TiB | 4294967296 | 4 GiB | 50642944 bytes | Not tested |
| 64 TiB | 17179869184 | 16 GiB | 202244096 bytes | Not tested |
| 256 TiB | 68719476736 | 64 GiB | 808660992 bytes | 3244032 bytes |
| 1 PiB | 274877906944 | 256 GiB | 3234246656 bytes | 12730368 bytes |
| 2 PiB | 549755813888 | 512 GiB | Not tested | 25370624 bytes |
| 4 PiB | 1099511627776 | 1 TiB | Not tested | 50647040 bytes |

Ext4 metadata does cause scattered physical allocation in the map. At 1 PiB,
normal allocation produced 786464 numbered FIEMAP mapping rows for the map,
versus 3095 for bigalloc, inferred from the final displayed indices.
The retained tail shows predominantly single 4 KiB allocated regions separated
by large logical holes, reaching the end of the 256 GiB map.
`filefrag` separately summarized these as "7802 extents found" and
"14 extents found"; that summary must not be confused with the number of
numbered sparse mappings or allocated pages.

Post-mkfs values are **total** allocation at checkpoint B, including the prior
small raw semantics probe, not isolated mkfs deltas. The raw probe resets its
logical blocks to GENERATED but can leave a sparse map page allocated.

## 1 PiB conclusion

**The current device exposes exactly 1125899906842624 bytes.** With a
4096-byte device block, independent division gives 274877906944 logical
blocks and therefore 274877906944 map bytes, or 256 GiB apparent size.
Creation, `blockdev --getsize64`, highest-LBA I/O, and map `stat` agreed.
No 64 KiB ext4 blocks or geometry substitution was needed.

Both mkfs commands above succeeded. The common actual filesystem features were:

```text
has_journal ext_attr dir_index filetype meta_bg extent 64bit flex_bg
sparse_super large_file huge_file dir_nlink extra_isize metadata_csum
```

Bigalloc additionally set `bigalloc`. Both reported 274877906944 filesystem
blocks, 268435456 inodes, 256-byte inodes, 64-byte group descriptors, and a
1 GiB logical journal. Normal allocation used 32768 blocks/group and
8388608 groups; bigalloc used 8388608 blocks/group, 32768 clusters/group,
and 32768 groups. Thus bigalloc reduced the group count by 256 while leaving
the inode count and 4 KiB block size unchanged.

| 1 PiB question | 4K normal | 4K / bigalloc 1M |
|---|---:|---:|
| Format time | 98.114 s | 0.423 s |
| Backing physical after format | 3771199488 bytes | 14868480 bytes |
| Map physical after format | 3234246656 bytes | 12730368 bytes |
| First mount time | 9.789 s | 0.039 s |
| `df -B1` total filesystem bytes | 1125759783399424 | 1125826871427072 |
| `df -B1` available bytes before file creation | 1069464771256320 | 1069527577972736 |
| Known-file writes/read/exact verification | Pass | Pass |
| Unmount/remount/read verification | Pass | Pass |
| Remount time | 9.785 s | 0.039 s |
| `e2fsck -fn` | 84.636 s, exit 0 | 3.154 s, exit 0 |

`df` excludes filesystem metadata overhead from its total, and available
space also reflects the unchanged default 5% reserved-block policy.
The raw superblock block count, not `df`'s available-byte column, verifies the
exact 1 PiB filesystem geometry.

### 1 PiB physical checkpoints

All numbers below are exact bytes from synchronized `stat`, not apparent sizes.
The backing remains 1 PiB apparent; the map remains 256 GiB apparent.

| Checkpoint | Normal backing | Normal map | Bigalloc backing | Bigalloc map |
|---|---:|---:|---:|---:|
| A: created | 0 | 0 | 0 | 0 |
| B: mkfs | 3771199488 | 3234246656 | 14868480 | 12730368 |
| C: first mount | 3771199488 | 3234246656 | 14868480 | 12730368 |
| D: files written | 3838386176 | 3234271232 | 82046976 | 12750848 |
| E: unmounted | 3838402560 | 3234271232 | 82063360 | 12750848 |
| F: remounted/read verified | 3838402560 | 3234271232 | 82063360 | 12750848 |
| G: fsck completed | 3838402560 | 3234271232 | 82063360 | 12750848 |

Mounting with background initialization disabled did not increase allocation.
Writing the two files added approximately their 64 MiB of real data, plus
small metadata/journal allocations. All other capacities' A-G checkpoints
are retained in their `result.json` files.

### 1 PiB operation timing details

Each cell is **normal / bigalloc 1M**. Wall/user/system columns are seconds;
RSS is KiB. All listed command and GNU time exit statuses were 0.
GNU time's CPU measurements are rounded to hundredths, so 0.00 is not proof
of zero CPU cost. Parallel work can make combined CPU time exceed wall time.

| Operation | Wall | User | System | Maximum RSS |
|---|---:|---:|---:|---:|
| Device creation | 0.008 / 0.011 | 0.00 / 0.00 | 0.00 / 0.00 | 4224 / 4224 |
| ublk exposure | 0.046 / 0.046 | 0.03 / 0.03 | 0.01 / 0.00 | 20352 / 20096 |
| mkfs dry run | 1.069 / 0.009 | 0.80 / 0.00 | 0.25 / 0.00 | 545664 / 5120 |
| mkfs | 98.114 / 0.423 | 9.68 / 0.03 | 7.87 / 0.03 | 563968 / 5248 |
| First mount | 9.789 / 0.039 | 0.00 / 0.00 | 9.44 / 0.03 | 2944 / 2944 |
| File write/fsync | 0.257 / 0.229 | 0.03 / 0.03 | 0.05 / 0.06 | 20096 / 20224 |
| File read/verify | 0.087 / 0.088 | 0.06 / 0.06 | 0.01 / 0.01 | 22348 / 22348 |
| Unmount | 1.541 / 0.031 | 0.00 / 0.00 | 1.50 / 0.02 | 2688 / 2944 |
| Remount | 9.785 / 0.039 | 0.00 / 0.00 | 9.45 / 0.03 | 2816 / 2816 |
| Read after remount | 0.127 / 0.129 | 0.06 / 0.06 | 0.03 / 0.03 | 22348 / 22216 |
| Final unmount | 1.533 / 0.019 | 0.00 / 0.00 | 1.50 / 0.01 | 2688 / 2816 |
| e2fsck | 84.636 / 3.154 | 79.90 / 3.14 | 47.22 / 0.28 | 825724 / 89856 |
| Device shutdown | 0.125 / 0.275 | 0.03 / 0.03 | 0.01 / 0.01 | 20224 / 20224 |

## Conventional versus bigalloc

At 1 PiB, bigalloc was approximately 232 times faster to format, used
254 times less physical backing and map allocation, mounted about
250 times faster, and completed fsck about 27 times faster.
The similar inode count means these improvements are not simply a lower-inode
comparison. The 256-fold smaller block-group count materially reduces sparse
metadata placement and map-page materialization.

The 256 TiB comparison showed the same direction: about 1.631 GiB combined
post-format allocation with normal geometry versus 6.727 MiB with bigalloc.
The 4 PiB bigalloc probe used only 104.641 MiB combined after formatting,
mounted in 0.14 seconds, and completed fsck in 15.95 seconds.

Bigalloc allocates virtual space in 1 MiB clusters. This has internal
fragmentation costs for small files and is not a universal replacement for
normal ext4 allocation. Sparse physical consumption does not imply every
reserved cluster is physically written.

## Practical limits and gaps

The observed hard failure was the **native ext4 backing-file limit** at
16 TiB; XFS-hosted files removed that obstruction for every requested size.
No ublk, kernel block-layer, ext4-format, addressing, memory, or configured
storage/time limit was reached in the successful primary ladder.

Conventional 1 PiB was usable within the bounds but not nearly free:
roughly 6.524 GiB after mkfs, 98 seconds to format, 10 seconds to mount,
and 85 seconds to check. Normal metadata placement materialized about
3 GiB of the sparse map despite its one-byte-per-block representation.
These are practical costs that grow with geometry, not a measured
architectural ceiling.

No practicality stopping point was encountered through 4 PiB bigalloc.
Conventional 2/4 PiB and anything above 4 PiB were not tested; the absolute
maximum and the eventual time/storage ceiling remain unknown.
No run needed timeout termination or suffered memory exhaustion.

These are single runs on a shared VM, not repeated or cold-cache benchmarks.
Caches were not dropped. Timed foreground RSS excludes kernel memory and the
separate backend. Backing/map totals exclude container filesystem overhead.
Most inode tables and journal data remained lazily initialized;
long-lived default mounts, dense populations of files, full inode-table
initialization, default inode density, crash recovery, and production safety
are not established. The exact native-host maximum below 16 TiB was not
binary-searched. No driver redesign or performance optimization was made.

## Evidence and harness validation

`tests/results/ext4/` contains environment/storage snapshots, tool configuration,
build hashes, raw geometry/df/check outputs, capped dry runs, GNU time files,
allocation observations, and per-case JSON. The environment snapshot precedes
the primary XFS ladder; the native-host control ran first.
Each JSON stage records its exact sanitized command, wall/user/system time,
maximum RSS, timeout, exit status, and produced-output count.
Only repetitive `filefrag` rows and redundant raw timings of stat/du collectors
are omitted from the published extracts; their JSON measurements remain.
The complete capped-output archive was preserved outside the repository.
No access/provisioning scripts or private machine identifiers are included.

Release builds and the engine, CLI, and four nonprivileged collector checks
passed. The final harness also passed a separate real-device 256 MiB baseline,
SIGTERM interruption while mounted with verified mount/backend/device/file
cleanup, and an explicitly injected e2fsck exit-7 test that correctly returned
CLI exit 1 despite successful file I/O. Those intentionally interrupted/error
tests are separately labeled `harness-256mib-*`; they are **not capacity
failures or evidence of filesystem corruption**.

The final harness converts SIGTERM into exception-based unwinding, terminates
its owned timeout command before filesystem cleanup, and returns nonzero on
failed fsck. SIGKILL, kernel failure, or power loss cannot provide automatic
cleanup guarantees. Every capacity case recorded successful owned-resource
cleanup; the XFS container mount, loop, image, and ublk devices were verified
absent afterward.
