# Design and on-disk formats (versions 1 and 2)

## Goals and non-goals

Expose a conventional Linux block device with a very large logical address
space, stable generated contents, and sparse physical storage. Keep the block
state machine obvious and testable without ublk. Favor readable C++20 and
ordinary Linux file operations over throughput.

Non-goals: compression, deduplication, distributed or network storage,
snapshots, journals, transactions, a custom kernel module, online management,
or cryptographic confidentiality.

## Terminology and geometry

* `B`: the one logical block size; power of two, 512 through 4096 bytes.
* `N`: a zero-based logical device block number.
* `C`: block count; requested capacity rounded down to a multiple of `B`.
* Data offset: `N * B`. Map offset: `N`, **one byte per block**.

Capacity is `C * B`, nonzero and within signed 64-bit `off_t`. Sparse host-file
and Linux/guest-filesystem limits may be lower. No byte-granularity engine or
partial-block read/modify/write path exists.

Linux ublk requests count **512-byte sectors**, even on a 4096-byte logical
device. `request.cpp` verifies sector alignment, converts to `(first, count)`
logical blocks, verifies device bounds and buffer size, and splits data I/O.
Misaligned requests fail with `EINVAL`; they are never rounded. The adapter
advertises the same geometry to the kernel. Current block sizes also fit the
usual 4 KiB Linux page size.

## Persistent files

Three files form a definition: a small text config and two primary mutable
sparse files. Default names are `disk.conf`, `disk.conf.data`, `disk.conf.map`.
In legacy version 1, custom data/map paths are supported. The config saves normalized absolute
paths; reopen does not depend on the current directory. Moving a definition
requires updating paths offline.

Example version-1 config:

```text
genblock 1
generator splitmix64-v1
block_size 4096
block_count 65536
seed 42
data "/var/lib/genblock/disk.data"
map "/var/lib/genblock/disk.map"
dictionary 3 "/var/lib/genblock/corpus.bin"
dictionary 1 "/var/lib/genblock/other.bin"
```

The fixed header is followed by zero or more dictionary records in index order.
Numbers are decimal. Paths are emitted with C++ `std::quoted` escaping
(`\"`, `\\`). Each dictionary record saves its complete-block count followed
by its path. The version and generator identifier are checked; unknown header
formats fail. Dictionary indices cannot be removed/reordered. Config files
larger than 1 MiB are rejected.

Legacy creation uses `O_EXCL`, reserves/locks the config, creates files with mode 0600,
and uses `ftruncate`: data length is `C * B`, map length is **exactly `C`**.
There is no map initialization loop and no allocation proportional to capacity.
Data and map are synchronized before finishing the config; parent directories
are synchronized. A failed creation removes only names it exclusively created.
A power loss during creation can leave an incomplete definition; there is no
automatic recovery. Existing files are never truncated by `create`.

### Version-2 volume directories

`create DIRECTORY CAPACITY --directory` creates a private (0700) directory
containing `volume.conf`, `data`, and `map`. Its ordered header is:

```text
genblock 2
generator splitmix64-v1
volume_id b4466885-5a14-5f80-baad-181bdaea2b43
block_size 4096
block_count 65536
seed 42
data "data"
map "map"
dictionary 3 "dictionaries/corpus.bin"
```

The dictionary record is optional. The UUID is required; `--id` supplies one or
the creator draws a random v4 UUID using `getrandom`. UUID syntax is validated,
but caller-supplied versions are unrestricted. UUID identity does not affect
generated content. `--seed` retains its existing default/override behavior.
No header/trailer is added to data or map; their exact lengths are unchanged.

The old parser accepted only version 1, fixed header order, dictionary records
afterward, and absolute paths. Adding an optional identity record would not be
readable by old binaries. Version 2 therefore makes incompatibility explicit.
New readers still accept unchanged version-1 files, and the original create
syntax still emits version 1; there is no automatic conversion.

Version-2 data/map names are fixed relative references. All relative paths are
resolved against the config directory, never the process working directory.
Dictionary registration uses the supplied path's normal working-directory
semantics, then saves an in-volume relative reference. Paths resolving outside
the volume, including symlink escapes, are rejected: a v0.2 limitation.
Dictionary files are not copied automatically and must remain immutable.
An offline directory move preserves all states and identity.

### Directory publication, deletion, and sweep

The containing root must already exist. Lifecycle directory names are
`<name>.tmp-<UUID>` and `<name>.deleting-<UUID>`; final names cannot contain
either reserved marker. Only use these names inside a dedicated managed root.
An empty owner-private directory bearing a valid reserved name is recognizable
as an interrupted operation; there is no separate ownership-marker file.

Create takes an exclusive advisory root-directory lock, checks the destination,
creates/locks the staging directory, then releases the root lock while building.
It creates config/data/map exclusively with mode 0600, sizes data/map,
`fdatasync`s data and map, writes and `fdatasync`s the config, then `fsync`s the
staging directory. Under the exclusive root lock, it publishes with Linux
`renameat2(RENAME_NOREPLACE)` and `fsync`s the parent before returning. There is
no replacing-rename fallback. Every existing destination, even an empty
directory or a matching UUID, fails untouched. A same-ID interrupted staging
directory must be swept before retrying creation.

Delete takes the exclusive root lock and a nonblocking exclusive volume lock,
validates the definition and owned layout, and locks its files. It renames to
the sibling tombstone without replacement, `fsync`s the parent, then releases
the root lock. It removes non-config files and deepest-first dictionary
directories, synchronizing directories while retaining the dictionary manifest.
After synchronizing those removals, it unlinks the config, `fsync`s the volume,
removes the empty tombstone, and `fsync`s the parent again.

Sweep holds a shared root-directory lock and visits only direct children. It
requires exact reserved UUID naming, real owner-private directories (current
user or root), a recognized layout, and nonblocking exclusive directory/file
locks. A busy entry is reported as "in progress" and retained. Unknown names,
symlinks, special files, unexpected contents, mismatched identities and corrupt
completed configs are retained. Staging permits missing files and a prefix of
the initial config; tombstones permit partial removal of registered contents.
Deletion never follows symlinks or recursively removes unknown files.

Version-2 Engine instances hold a shared volume-directory lock throughout their
lifetime in addition to the existing exclusive file locks. This prevents
delete/sweep from removing a live backend. Locks are advisory, not protection
against manual edits or unrelated programs. RecipeReader remains an unlocked,
read-only view requiring caller-managed quiescence. Move volumes only offline.

Before publication, only staging is visible; afterward the final definition is
complete. Delete hides the final name before removing contents. Failed calls
can leave a complete final volume or recognizable lifecycle debris: inspect
and sweep before retrying. These namespace guarantees assume a local Linux
filesystem honoring sync and rename semantics. They do not make block writes
transactional, add ublk recovery, or guarantee power-failure behavior on
untested storage.

Dictionary registration appends a record and synchronizes the config. A partial
append is rolled back when possible on a runtime error; a crash can tear it.
An incomplete record is an error on reopen, not an invented dictionary. Keep
backups of the small config; it contains the identity and geometry.

## Map states

| Byte | Name | Logical contents |
|---|---|---|
| 0 | GENERATED | `generate(seed, N)`, exactly `B` bytes |
| 1 | WRITTEN | data file at `N * B` |
| 2 | ZERO | exactly `B` zero bytes |
| 3..7 | RESERVED | error (`EIO` at ublk boundary) |
| 8..255 | DICTIONARY | dictionary index `byte - 8` |

An unregistered dictionary reference is an error. A map read returning EOF is
corruption, not an implicit default state.

**The map determines logical contents. Physical allocation does not.** A
WRITTEN block that happens to be a backing-file hole reads zero from that file.
Conversely, generated/zero/dictionary states ignore any stale backing contents.
There is no `SEEK_HOLE`-based authority test.

Zero deliberately means GENERATED in the map: holes in sparse files read as
zero, so an enormous untouched device needs essentially no map initialization.
Explicit zero contents require a nonzero map byte to distinguish them.

## Read state machine and generator

`read_block(N, buffer)` reads the map byte, then switches directly on the state:
generate, backing `pread`, buffer fill, or dictionary `pread`. Each buffer is
exactly `B` bytes. Read/write helpers handle short system calls and `EINTR`;
unexpected EOF is an error. The first implementation uses per-block calls.

`splitmix64-v1` uses the well-known SplitMix64 output mixer:

```text
mix(x):
    x = (x XOR (x >> 30)) * 0xbf58476d1ce4e5b9
    x = (x XOR (x >> 27)) * 0x94d049bb133111eb
    return x XOR (x >> 31)

s = seed XOR mix(N)
for each 8-byte word in block:
    s += 0x9e3779b97f4a7c15
    output little_endian_64(mix(s))
```

All arithmetic is unsigned modulo 2^64. Every block starts independently;
generating `N` never requires generating `N-1`. The saved 64-bit seed determines
generated contents, independently of the version-2 UUID. Default creation draws
it from `std::random_device`; supplying `--seed` deliberately makes those
contents reproducible. Identical seed and geometry
produce identical devices. Explicit little-endian output is architecture stable.
The format/version must change if generation changes.

This inexpensive generator gives nonconstant, pseudorandom-looking test bytes.
It is **not cryptographic**. The mixer is a permutation, so different LBAs under
one seed start differently, but short prefixes can coincide and streams can
overlap; do not claim guaranteed globally unique content or adversarial
compression/dedup resistance. Statistical benchmarking is future work, not an
initial validation result.

## Writes and durability

An ordinary write first completes a full backing-file `pwrite`, then writes map
byte 1. Zero input is still a normal backed write; there is no content
deduplication or automatic zero detection.

This ordering prevents runtime publication of WRITTEN before the data write
succeeds. It does **not** prevent spontaneous kernel writeback of the map before
the data reaches stable media. An already-WRITTEN block is overwritten in place:
a failed/partial write can damage its previous contents even if the map remains
1. Multi-block requests can complete some blocks before a later failure.

FLUSH calls `fdatasync(data)` followed by `fdatasync(map)`. With serialized engine
calls, a successful flush persists earlier changes, subject to the host storage
honoring sync. The adapter advertises a volatile write cache and FUA; FUA calls
the same flush before acknowledging the request. Linux issues preflush through
the advertised FLUSH operation. Offline CLI write/assignment operations flush
before returning; orderly backend shutdown also flushes.

No journaling, checksums, transactional block/map commits, or data-write crash recovery are
claimed. Unflushed operations can be lost/reordered; map bytes can point to
incomplete data; range updates can be partial; dictionary appends can tear.
Concurrent operations must not run across flush; the adapter's one worker
ensures that. Never use this version for important data.

## DISCARD and WRITE_ZEROES

DISCARD changes map bytes to 0, then punches the corresponding backing range
using `FALLOC_FL_PUNCH_HOLE | FALLOC_FL_KEEP_SIZE`. The logical result is the
original generated contents, **not zero**.

WRITE_ZEROES changes map bytes to 2, then punches backing storage. It does not
punch map bytes: those bytes remember explicit zero contents. The kernel's
NOUNMAP flag does not require backing preallocation; the zero representation
remains logically valid but later ordinary writes can allocate host storage.

Map publication precedes reclamation intentionally, unlike a naive
punch-then-update sequence: a failed map write must not leave WRITTEN pointing
at destroyed backing data. Engine operations are serialized, so no request can
observe an intermediate transition. Power-loss atomicity is still not supplied.

Range transitions use bounded 64 KiB map buffers. After committing each chunk,
backing storage is reclaimed. For GENERATED, map zeroes are first written
normally; only complete allocation-unit-aligned interior ranges are punched.
The allocation unit comes from `fstatvfs(map).f_frsize`. Small/boundary regions
remain written zeroes, avoiding assumptions that Linux can punch one-byte holes
and preserving neighboring states. ZERO and dictionary ranges retain all their
map bytes.

Punch failures produce a warning once per Engine. The state transition still
succeeds, because reclamation is not authority. Host filesystems can zero
partial filesystem blocks without physically freeing them. Allocated space
therefore depends on host block size, filesystem behavior, and range alignment.

## Dictionaries

Register up to 248 arbitrary regular files. Empty files and files shorter than
`B` are rejected. At registration, `K = floor(file_size / B)` is persisted;
the trailing partial block is ignored, not padded or modified.

For state `8 + index`, read exactly one block at:

```text
dictionary_offset = (N % K) * B
```

Modulo uses the **device LBA**, not the assignment's start. It wraps naturally
across arbitrarily long assigned ranges. Reopening uses saved `K`; growth does
not alter addressing. A file shorter than registered geometry fails on reopen,
and a live truncation produces a short-read error. Content changes are not
detected: dictionaries must remain immutable for logical content stability.
In version 1 they are external operator-owned files. Version 2 confines them
inside the volume, and deleting the volume removes registered dictionary files.
Neither mode creates copied or locked snapshots.

Assignment publishes the dictionary map byte, then reclaims stale backing
storage. Ordinary writes subsequently replace dictionary state with WRITTEN.

## Concurrency and ublk lifecycle

Engine instances take nonblocking exclusive `flock` locks on config, data and
map for their lifetime. Multiple configurations sharing a backing/map inode are
also excluded. Device files must be distinct regular inodes; dictionaries cannot
alias those mutable files. Final symlinks are rejected when opening engine
files. Locks are advisory: external editors and other programs can still cause
corruption. Config updates and assignments are offline only.

The adapter uses libublksrv v1.9's public buffered target API:
`ublksrv_ctrl_init/add_dev/set_params/start_dev`, `ublksrv_dev_init`,
`ublksrv_queue_init/process_io`, target `init_tgt` and `handle_io_async`, and
`ublksrv_complete_io`. libublksrv owns ordinary request buffers and exchanges
uring commands with the kernel; backing operations use synchronous `pread`,
`pwrite`, `fallocate`, and `fdatasync`. No coroutine, async target I/O, user-copy,
zero-copy, recovery, or automatic buffer registration flags are enabled.

One hardware queue with depth 16 and 512 KiB data buffers is used. The target
does not submit extra backing I/O to the queue's ring. READ, WRITE, FLUSH,
DISCARD and WRITE_ZEROES are completed explicitly, including failures.
Unsupported operations complete with `EOPNOTSUPP`. Discard/zero ranges are
advertised up to 1 GiB/request without allocating a request data buffer.

The worker initializes its queue before the control thread starts the device,
then processes requests while START may scan partitions. Otherwise startup
could wait for I/O without a servicing worker. Runtime metadata is written using
libublksrv's JSON/pidfile APIs in its run directory (normally `/run/ublksrvd`);
it is not the durable device definition.

SIGINT/SIGTERM are blocked before creating the worker and consumed by
`sigtimedwait` in the control thread. No library call happens in a signal
handler. STOP drains/aborts the kernel queue, the worker exits, the engine
flushes, and device/control resources are released. `stop ID` verifies the
runtime target name to avoid accidentally stopping an unrelated target.
Operators must unmount/close users before shutdown. Force-killing the process
is not a safe shutdown and does not implement persistent-device recovery.

## Validation, limitations, and future work

The engine is exercised without ublk, including a 1 TiB logically sparse device,
all implemented states, reopening, map authority and boundary alignment.
Physical allocation observations are informative except the untouched sparse
file test: hole-punch effectiveness is not a fundamental correctness condition.
A failed backing write is induced with `RLIMIT_FSIZE` to check publication order.
There is a separate CLI lifecycle test and opt-in privileged integration test.

Directory-mode tests cover a literal version-1 generator golden check, UUID and
seed persistence, move/reopen with generated/written/zero/dictionary states,
existing-name preservation, external dictionary rejection, and locked sweep.
A test-only helper exits at 13 create and 11 delete persistence boundaries;
sweep must preserve complete published volumes, clean interrupted operations,
and retain unknown entries. This simulates process death, not loss of kernel
caches or a power cut. The production CLI has no fault-injection switch.
Privileged integration covers both formats, writes/flushes then stops/reopens
with the current engine, exercises discard/write-zeroes and ext4 mount/file I/O,
and deletes directory volumes after stopping. To exercise a separately built
v0.1 creator/backend against the new reader/backend, run as root:

```sh
python3 tests/integration.py build/genblock --legacy-binary /path/to/v0.1/genblock
```

The initial WSL2 environment's kernel disabled `CONFIG_BLK_DEV_UBLK`, so it
could not exercise kernel request transport or ext4 mount/teardown. Subsequent
validation on an Ubuntu 24.04 x86_64 VM with kernel `6.8.0-147-generic` and
ublk enabled passed the real privileged integration test: stable generated
reads, writes, flush, discard, write-zeroes, ext4 formatting, mount/file I/O,
unmount, and stop/delete. The ublk device inventory was unchanged afterward.
The release build and engine/CLI tests also passed, using libublksrv v1.9 in
an isolated non-default installation prefix. This is configuration-specific
validation, not crash consistency or XFS qualification. See README for commands.

The [ext4 capacity experiment](ext4-capacity-testing.md) subsequently passed
real-device formatting, mount/file I/O, remount verification, and read-only
fsck through 1 PiB with normal 4 KiB allocation and through 4 PiB with
4 KiB blocks plus 1 MiB bigalloc clusters. XFS hosted the sparse files after
native ext4 rejected a 16 TiB backing file. The report records exact timings,
physical backing/map allocation, explicit inode/lazy-init policies, and
remaining limits. No engine or adapter optimization was required.

Host maximum file sizes constrain virtual capacity. Filesystem metadata still
costs real storage, and sparse files inside a mounted filesystem normally read
as zero without accessing this backend. Generated LBAs are not a shortcut for
filesystem-aware file extent construction.

Future work should begin with XFS guest-filesystem integration, broader
workload/cold-cache experiments, crash fault injection, and measurement.
Coalescing map/backing I/O, improving aligned
map reclamation across chunk boundaries, and adding controlled queue
parallelism can follow if justified. They must preserve map authority, the
unchanged generator format, block geometry, and explicit discard/zero distinction.
