# Large-file preallocation on ext4/genblock

This report records the earlier supported-interface investigation. The later
[offline libext2fs experiment](ext4-offline-materialization.md) changes extent
metadata on an unmounted filesystem; it does not change the finding here that
there is no supported mounted SetValidData-equivalent operation.

## Motivation and terminology

The Windows SetValidData comparison motivates a question, not an assumed Linux
equivalence: can allocation reserve an enormous file without populating all its
data, and can existing GENERATED device contents then become file contents?

These are separate layers:

| Concept | Meaning |
|---|---|
| Sparse file hole | No file-to-device data mapping; file reads return zero |
| Allocated file extent | File owns logical device space; this says nothing about initialization |
| Unwritten ext4 extent | Allocated mapping whose file reads must return zero, regardless of device bytes |
| Initialized ext4 extent | File data reads use its mapped device blocks |
| GENERATED/WRITTEN/ZERO recipe | Device-level source of bytes, independent of ext4 extent flags |

The device's one-byte-per-logical-block map and all WRITE, DISCARD,
WRITE_ZEROES, dictionary, and FLUSH/FUA meanings remain unchanged.
Preallocation is not conventional storage compression and does not make
subsequent user-data writes free.

## Reusable tool

```sh
python3 tools/preallocate-file.py /mnt/test/huge.bin 1T --sync
python3 tools/preallocate-file.py /mnt/test/huge.bin 1TiB --sync --extents --replace
```

Integer suffixes are binary: `1G` means 1 GiB, `1T` means 1 TiB.
The second command **explicitly destroys prior contents** with `--replace`.
By default an existing name is refused; symlinks and multiply linked files
are rejected. Failed allocation leaves the owned file for inspection, possibly
sparse or partially allocated, and returns nonzero.

The tool creates/resets and truncates the file, invokes the standard Linux
`fallocate` utility against its inherited open descriptor, and optionally
fsyncs it. It does not write the whole file. JSON separates monotonic
creation/truncation, allocation, and optional fsync times. It reports file
length, `st_blocks` in 512-byte units, and `st_blocks * 512`.
That last quantity is **filesystem-reported allocation**, not physical storage
in genblock's sparse backing/map files. `--extents` sends potentially large
`filefrag -v` output to stderr, leaving JSON on stdout.

The equivalent basic shell operations are:

```sh
truncate -s 1TiB /mnt/test/new-file
fallocate --length 1TiB /mnt/test/new-file
```

On ext4, the first operation creates holes; the second reserves space using
unwritten extents. Neither is a request to expose previous device contents.
Existing initialized data is not erased by `fallocate` alone, which is why the
tool resets the file first when replacement is explicitly allowed.

## Supported Linux/ext4 semantics

`fallocate` mode 0 allocates space and makes newly allocated ranges read as
zero. `--keep-size` can allocate beyond EOF while the file remains length zero:
reads then return EOF, not a buffer of zeroes. Extending the file's size later
does not turn those unwritten extents into initialized data.

`--zero-range` preferably marks whole aligned blocks unwritten. It is not the
block device's WRITE_ZEROES operation. Partial filesystem blocks must preserve
neighboring bytes and may require real data I/O.

**There is no supported SetValidData-equivalent stale-data exposure interface
in the tested Linux 6.8/ext4 configuration.** The kernel's preallocation path
uses `EXT4_GET_BLOCKS_CREATE_UNWRIT_EXT`; its internal unwritten-to-initialized
conversion is tied to completed data I/O, not a userspace valid-data toggle.
Calling fsync or enlarging the file changes neither requirement.

The misleadingly named `FALLOC_FL_NO_HIDE_STALE` in the Linux 6.8 UAPI header
is a **reserved codepoint**, not a supported ext4 operation. The ext4 6.8
fallocate implementation rejects flags outside its supported mask. It was not
used as an undocumented experiment. Similarly, the private kernel function
that marks an extent initialized is not a supported userspace interface.

This boundary prevents a newly allocated file from disclosing data previously
stored in blocks belonging to another file. Root privileges do not turn raw
extent-flag editing into a safe or supported filesystem operation.
No kernel patch, raw ext4 metadata edit, debugfs write, or corruption trick is
part of this workflow.

## Experiment reproduction and measurement

Configure/build normally, then explicitly run on storage capable of holding a
1 PiB **apparent** backing file, such as the XFS-backed setup described in
[capacity testing](ext4-capacity-testing.md):

```sh
sudo python3 tests/ext4_materialization.py --run --binary ./build/genblock \
  --storage /path/to/xfs-storage --results ./new-normal-results --geometry normal
sudo python3 tests/ext4_materialization.py --run --binary ./build/genblock \
  --storage /path/to/xfs-storage --results ./new-bigalloc-results --geometry bigalloc-1m
```

Each invocation creates only its own disposable device/filesystem. Default
capacity is 1 PiB, device and ext4 blocks are 4096 bytes, inode ratio is
4194304 bytes, and mkfs uses:

```sh
mkfs.ext4 -F -b 4096 -i 4194304 -O 64bit,meta_bg,^resize_inode \
  -E lazy_itable_init=1,lazy_journal_init=1,nodiscard <owned-device>
```

Bigalloc adds `bigalloc` to the features and `-C 1048576`; mounts use
`noinit_itable`. These are explicit experimental policies, not distro defaults
or production recommendations. The installed mke2fs warns that 1 MiB clusters
are experimental. The prior capacity report/results are not replaced.

The harness first tests 8 MiB sparse/keep-size files, a single 4096-byte normal
write, aligned zero-range, and a two-byte partial zero-range. It then attempts
1 GiB, 1 TiB, 100 TiB, 1 PiB, 16 TiB, and 16 TiB minus one 4096-byte block.
Each file is removed before the next attempt; the owned filesystem is synced
before taking the next allocation baseline.

GNU time and the collector record commands, subsecond wall time, user/system
time, RSS, status, and capped command output. The tool records creation,
preallocation, and fsync separately; sample reads and each unmount/remount are
separately timed. Each run finishes with a separately timed `e2fsck -fn`.
Ordinary stages and allocation are bounded at 300 seconds, fsck at 180 seconds,
with a 48 GiB command address-space bound and sampled 128 GiB backing/map guard.

### Independent file and device observations

FIEMAP supplies logical/physical byte offsets and unwritten flags. It is
enumerated in bounded batches, rather than parsing `filefrag`'s summarized
fragment count as a count of allocated mappings. Counts below are returned
FIEMAP mapping runs, which can coalesce adjacent on-disk extent records;
they are not extent-tree leaf-record counts.

File reads use aligned 4096-byte `O_DIRECT` buffers at the beginning, middle,
last full block, and four deterministic pseudorandom positions. Extent mappings
are queried first; two reads distinguish first-read latency from warmed
metadata mapping. Whole-device read counters bracket the second read.
A written-block control checks that this observation method can see data reads.

**Raw reads of FIEMAP-derived physical locations and recipe inspection happen
only after clean unmount.** This follows the kernel FIEMAP documentation; raw
access to such locations while mounted is not a supported observation method.
The backend remains running for the offline reads. For a sample at file byte
offset `F` in extent `(L, P)`, the device LBA is `(P + F - L) / 4096`.
Mappings with unknown, delayed, encoded, shared, inline, or unaligned flags
are rejected. Device bytes are compared independently with the recorded
recipe byte, backing data, or a Python implementation of the documented
seed-42 generator. No raw device writes are used.

### Storage accounting and ratio

Per-file baselines precede creation after a filesystem sync. Endpoints follow
allocation/fsync, observation, and clean unmount. Thus deltas include the
small inode/extent/bitmap/journal changes and unmount overhead, not user data.
Backing and map physical quantities are `st_blocks * 512`.

If `--host-container-file /path/to/owned/storage-image` is provided, the harness
also measures that outer image's actual allocated bytes. Its delta is the
total measured host growth and is **not added again** to backing/map deltas.
Without it, total means backing-plus-map charges only, excluding host
filesystem bookkeeping. The JSON states the scope explicitly.

The reported ratio is requested logical file bytes divided by positive
incremental measured host bytes. A zero/nonpositive delta yields no finite
ratio; reused allocation must not be presented as an invented compression
factor.

## Observed results

Tests used Ubuntu 24.04.5, kernel `6.8.0-147-generic`, e2fsprogs 1.47.0,
util-linux 2.39.3, GCC 13.3.0, libublksrv v1.9, and liburing 2.5.
The VM had 16 virtual CPUs and 62 GiB RAM with no swap.
Each geometry used a 1 PiB filesystem and 4096-byte device/filesystem blocks.
Backing/map storage was XFS in a 160 GiB sparse loop image on native ext4.
XFS discard was enabled. Normal and the reported bigalloc measurements each
used their own fresh image.

**Allocation works without bulk data writes, but it does not reveal GENERATED
contents through an unwritten ext4 file.** The largest fully allocated file
demonstrated was **17592186040320 bytes: 16 TiB minus 4096 bytes**, in both
geometries. Both 100 TiB and 1 PiB file requests were rejected, despite the
1 PiB filesystem having ample free space.

### Semantics observations

The following observations held in both geometries. Raw device observations
were taken offline at the same physical first-block LBA: 71 in normal ext4,
8960 in the isolated bigalloc run.

| Operation | File extent / size | File first block | Device recipe / raw data | Device data-read sectors for file read |
|---|---|---|---|---:|
| `truncate -s 8388608` | 8 MiB sparse, zero allocated blocks | Zero | No mapped physical data block | 0 |
| `fallocate --keep-size -l 8388608` | Size 0, 8 MiB reserved, unwritten | EOF until file size is extended | Not inferred from EOF | - |
| Extend keep-size file to 8 MiB | Unwritten | Zero | GENERATED, nonzero deterministic bytes | 0 |
| Write/fsync one 4096-byte block | First block initialized; remainder unwritten | Known nonzero payload | WRITTEN, matching payload | 8 |
| Aligned `--zero-range -o 0 -l 4096` | First block becomes unwritten | Zero | Still WRITTEN, original nonzero payload retained | 0 |
| Rewrite first block, then `--zero-range -o 1 -l 2` | First block initialized | Only bytes 1 and 2 zeroed; neighbors preserved | WRITTEN, matching modified payload | 8 |

The partial-zero result was verified against the exact expected payload hash,
not merely classified as nonzero. The aligned zero-range result demonstrates
particularly clearly why filesystem zeroes are not device ZERO: the raw
payload and recipe stayed WRITTEN while file reads became zero.
No sampled data block transitioned to device ZERO in these tests.

Each successful huge-file allocation was checked at seven positions. All
file reads returned zero and the counted direct reads submitted **zero
device read sectors**. At 1 TiB all seven corresponding recipe bytes were
GENERATED. At 1 GiB and the near-16 TiB boundary, six were GENERATED and one
was WRITTEN stale test data reused from the probe. Both kinds of nonzero raw
content remained hidden by unwritten extent semantics.

This is not an inference from a buffered zero-filled page cache:
`O_DIRECT` bypassed file data caching, FIEMAP marked the mappings unwritten,
and the initialized-block positive control registered an actual eight-sector
device read. Metadata lookup was warmed outside the counter interval.
Independent raw reads matched the seed/LBA generator or authoritative backing
data after unmount.

### Timing table

Creation/truncation and fsync are microseconds; allocation and unmount are
seconds. Read latency is the mean of seven direct reads with warmed metadata
mapping, in microseconds. These isolated tool timings exclude Python/process
startup; whole-command GNU time evidence is also retained.

| Geometry | Requested size | Create/truncate us | Preallocation s | File fsync us | Sample read us | Unmount s | Result |
|---|---|---:|---:|---:|---:|---:|---|
| Normal | 1 GiB | 57 | 0.005385 | 194 | 5.51 | 1.536518 | Allocated, unwritten, zero reads |
| Normal | 1 TiB | 61 | 0.995328 | 267 | 5.77 | 1.682342 | Allocated, unwritten, zero reads |
| Normal | 16 TiB - 4 KiB | 59 | 22.378905 | 196 | 6.58 | 4.516189 | Allocated, unwritten, zero reads |
| Bigalloc 1M | 1 GiB | 61 | 0.004324 | 176 | 7.70 | 0.017249 | Allocated, unwritten, zero reads |
| Bigalloc 1M | 1 TiB | 71 | 0.753991 | 176 | 5.58 | 0.021799 | Allocated, unwritten, zero reads |
| Bigalloc 1M | 16 TiB - 4 KiB | 59 | 12.300378 | 189 | 5.79 | 0.128468 | Allocated, unwritten, zero reads |

Whole-filesystem setup in this separate run took 109.643 seconds to format
normal ext4 and 0.420 seconds for isolated bigalloc. The final, separately
timed fsck took 85.865 and 3.114 seconds respectively, exiting 0 through all
five passes. These checks ran **after the test files were removed**, validating
the resulting filesystem/cleanup rather than retaining every huge inode for
fsck. The earlier capacity report's 98.11/0.42-second format results remain
unchanged.

### Allocation/storage table

Every successful resulting logical file size exactly equaled its request.
All numbers below are bytes. Host growth is measured from the outer image's
allocated blocks; backing/map growth is separately measured, not added to
that image delta a second time.

| Geometry | File logical bytes | File filesystem-allocated bytes | Backing growth | Map growth | Total outer-image growth | Logical / host growth | FIEMAP runs, all unwritten |
|---|---:|---:|---:|---:|---:|---:|---:|
| Normal | 1073741824 | 1073745920 | 126976 | 0 | 126976 | 8456.3 | 9 |
| Normal | 1099511627776 | 1099511824384 | 66465792 | 16384 | 66465792 | 16542.5 | 8235 |
| Normal | 17592186040320 | 17592189136896 | 1051734016 | 196608 | 1051701248 | 16727.4 | 131520 |
| Bigalloc 1M | 1073741824 | 1074790400 | 61440 | 0 | 61440 | 17476.3 | 1 |
| Bigalloc 1M | 1099511627776 | 1099539939328 | 512000 | 86016 | 593920 | 1851279.0 | 52 |
| Bigalloc 1M | 17592186040320 | 17592621203456 | 7499776 | 1556480 | 9039872 | 1946065.8 | 901 |

For example, 1 TiB reservation consumed about 63.39 MiB of additional outer
storage in normal ext4 versus 580 KiB in bigalloc. Near 16 TiB it consumed
about 1002.98 MiB versus 8.62 MiB. These enormous ratios describe a **virtual
reservation whose file contents are unwritten zeroes**, not compression of
a written TiB of arbitrary data.

Filesystem `st_blocks` includes reservation rounding and extent metadata,
which is especially visible with 1 MiB clusters: the near-16 TiB bigalloc
file reports about 415 MiB more than its logical length. This is not 415 MiB
of additional materialized user data. FIEMAP covered the full requested data
range without sparse holes. Device-file charges and outer-image growth differ
slightly because they measure different layers of allocation/bookkeeping and
reuse; the measured values are reported rather than equated.

### Failed requests: per-file limit, not filesystem capacity

Each listed request was attempted in both geometries with:

```sh
python3 tools/preallocate-file.py <owned-file> <requested-bytes> --sync
```

| Request | Bytes | Normal truncate time us | Bigalloc truncate time us | Outcome in both |
|---|---:|---:|---:|---|
| 100 TiB | 109951162777600 | 74 | 68 | `EFBIG`, `[Errno 27] File too large` |
| 1 PiB | 1125899906842624 | 61 | 61 | Same |
| 16 TiB exactly | 17592186044416 | 58 | 63 | Same |

The tool exited 1 during `create_truncate`; **fallocate was not reached**.
Each file remained size zero with zero filesystem allocation. The inode and
cleanup metadata still cost 28672 backing/outer-image bytes, with zero map
growth. No ratio is assigned to a failed allocation.

The accepted boundary is `(2^32 - 1) * 4096` bytes. Ext4's extent format has
32-bit file logical block positions, separately from larger physical block
addresses and 64-bit filesystem block counts. The installed kernel refused
the next complete 4096-byte block. The `64bit` feature and 1 MiB bigalloc
clusters did **not** remove this 4 KiB-block per-file limit.
This is an ext4 per-file limit in the tested geometry, not a genblock/ublk
capacity limit or exhaustion of the PiB filesystem's free space.

### Measurement correction: shared-container repeat

An initial bigalloc run reused the normal run's XFS image immediately after
the normal device files were deleted. Its positive backing/map charges were
accompanied by negative image deltas, reflecting deferred storage reclamation
from the preceding cleanup. Those image deltas cannot support a file-allocation
ratio. The initial evidence is preserved under `bigalloc-shared-container`.

| Successful request in initial repeat | Allocation s | Outer-image delta bytes |
|---|---:|---:|
| 1 GiB | 0.010078 | -24981504 |
| 1 TiB | 0.772388 | -261390336 |
| 16 TiB - 4 KiB | 12.701673 | -4968050688 |

The primary bigalloc tables above instead use a **fresh independent image**,
with the same XFS size/block geometry/discard option and ext4 options.
No negative or reused-container delta was turned into a claimed compression
factor. Existing physical metadata is also reused between files within a run;
these are incremental costs in the documented order, not repeated pristine
filesystem measurements.

## Findings and limits

Bigalloc materially reduced metadata storage growth and returned mapping
fragmentation. At the largest tested file it reduced allocation time from
22.38 to 12.30 seconds and host growth by about 116 times. Its effect on
file allocation time was much smaller than on PiB filesystem formatting.
It did not change the zero-read/security behavior or permit a 100 TiB file.

The rapid supported sequence stops at **allocated-but-unwritten zeroes**.
There is no subsequent supported no-data-write step in this configuration
that simply marks the range initialized and exposes existing GENERATED bytes.
Ordinary writes initialize the touched blocks and publish WRITTEN, replacing
the generated recipe for those blocks. Zero-range intentionally hides prior
raw data instead of exposing it.

Only representative data blocks were inspected, not every device recipe byte.
The file's full allocated coverage and unwritten mapping status were checked
with FIEMAP. These are single runs on a shared VM, not cold-cache or
production-performance claims. Subsequent real data writes consume backing
storage; the thin host cannot necessarily absorb all virtually reserved bytes.
No larger filesystem block size, another guest filesystem, newer kernel
zeroing API, or unsafe extent-initialization shortcut was tested.

`tests/results/ext4-materialization/` preserves public environment/version/build
information, actual commands, timings, filefrag/stat/du/ls outputs, sample
hashes and recipe bytes, positive read-counter controls, and failures.
Only repetitive extent rows and redundant stat/du/ls timing text were omitted
from published extracts; JSON retains their timings. Inapplicable failed-file
ratio fields are suppressed; original capped archives are retained externally.

The final release build and all six CTest entries passed on real Linux:
engine, CLI, collector, materialization tool (five checks), existing ublk
integration, and the new opt-in materialization smoke test.
In WSL, the four ordinary tests passed and both privileged tests skipped
clearly. No driver changes were necessary.

## Project-specific alternative, not implemented

Changing the recipes of a file's **unwritten** extents to GENERATED or
dictionary states does not bypass ext4's zero-read rule. Merely
preallocating, obtaining FIEMAP, and assigning recipes offline is insufficient.

For an already **initialized** file, a possible controlled experiment is:
complete normal writes, fsync, obtain and validate all physical extents, close
the file, unmount cleanly, stop genblock, assign the corresponding full device
block ranges using the existing offline CLI, restart, and mount/read normally.
The filesystem stays authoritative for allocation; its metadata blocks must
never be assigned. Reject holes, delalloc, encoded/shared mappings, stale
snapshots, and incompatible block geometries. Dictionary selection remains
based on device LBA modulo registered dictionary length, not file offset.

This does not remove the initial whole-range initialization cost on the tested
kernel, so no helper pretending to provide SetValidData was implemented.
Raw block-device experiments already expose GENERATED data without any
filesystem, but are not the same as an ext4 file.

## Sources

- [fallocate syscall semantics](https://man7.org/linux/man-pages/man2/fallocate.2.html).
- [FIEMAP flags and offline raw-access requirement](https://www.kernel.org/doc/html/v6.8/filesystems/fiemap.html).
- [Linux 6.8 fallocate UAPI flags](https://github.com/torvalds/linux/blob/v6.8/include/uapi/linux/falloc.h).
- [Linux 6.8 ext4 fallocate and post-I/O conversion](https://github.com/torvalds/linux/blob/v6.8/fs/ext4/extents.c).
- [On-disk ext4 extent fields and length bounds](https://github.com/torvalds/linux/blob/v6.8/fs/ext4/ext4_extents.h).

The current online fallocate manual also describes newer options not present
in util-linux 2.39.3; those are not claimed as tested interfaces here.
