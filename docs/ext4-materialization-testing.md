# Offline ext4 materialization: testing and measurements

This experiment tests the [offline libext2fs tool](ext4-offline-materialization.md)
on real ublk devices, not by editing procedural backing files. Previous
[filesystem-capacity](ext4-capacity-testing.md) and
[preallocation](ext4-large-file-materialization.md) results remain separate and
unchanged.

## Environment and method

Ubuntu 24.04.5 LTS, x86_64 kernel 6.8.0-147-generic, 16 virtual CPUs, 62 GiB RAM,
no swap; GCC 13.3.0, CMake 3.28.3, e2fsprogs/libext2fs 1.47.0, util-linux 2.39.3,
libublksrv v1.9 (`6d0d922614ec18e6f2b5d476af8d540a1d9c1de8`), liburing 2.5.
Device and filesystem blocks are 4096 bytes; device seed is 42.
Small/medium backing files use native ext4. PiB backing files use fresh,
separate 160 GiB sparse XFS loop containers, because native 4K ext4 cannot
represent a PiB-long backing file. The inner filesystem remains ext4.

Every format uses these validated options, after a separately captured `-n`
dry run:

```sh
mkfs.ext4 -F -b 4096 -i 4194304 -O 64bit,meta_bg,^resize_inode \
    -E lazy_itable_init=1,lazy_journal_init=1,nodiscard "$DEV"
# Bigalloc additionally uses -O 64bit,meta_bg,^resize_inode,bigalloc
# and -C 65536 or -C 1048576, explicitly labeled.
mount -t ext4 -o noinit_itable,noatime "$DEV" "$MNT"
```

The harness records device creation/start, format, mount, preallocation,
unmount, inspect, dry-run, mutation, three independent fsck calls, remounts,
sample checks, and shutdown separately. GNU time records command wall/user/
system time, maximum RSS, and exit status. Python monotonic timers cover
in-process observations. The file helper separately records create/truncate,
fallocate, and fsync time. Fast operations retain subsecond precision.

Tool command time includes validation, global fsck preflight, manifests, and
conversion. Its internal conversion timer starts immediately before the unclean
marker and ends after flush and final read-only verification. It excludes the
preflight, initial inventory, and precommit-manifest creation. Both times are
reported; apparent bytes/second using that internal timer is **metadata
materialization throughput, not physical data-write throughput**.

Apparent file size is `st_size`; host physical charge is `st_blocks * 512`.
Back/map and outer-container values are recorded independently. A map byte is
one device block: a 1 PiB / 4096-byte device has 274877906944 logical blocks and
a 256 GiB apparent map. Allocation does not imply initialization.
Signed host growth is measured, not inferred from logical allocation.
Zero conversion growth makes a conversion-only size/growth ratio undefined,
not an infinite compression claim.
Storage charges cover device backing/map files and, separately, their enclosing
container. Binaries, manifests, and evidence written outside that container are
not included; these are device-storage measurements, not whole-machine disk use.

## Verification and gate order

Normal ext4 first: 1 GiB/64 MiB, 8 GiB/1 GiB, 64 GiB/32 GiB.
Then repeat those devices/files with 64 KiB bigalloc clusters and 1 MiB
clusters. Only after all pass, test 1 TiB devices in normal and 1 MiB bigalloc
geometries. PiB tests follow successful medium controls and verified cleanup.

The file is created with normal fallocate, never filled with data. Before
conversion, FIEMAP must cover the whole file with unwritten extents and direct
file reads must return zero. After clean unmount, raw device reads independently
match the seed/LBA generator. The harness scans **every target data-block recipe
byte**, not just sampled bytes, before conversion, afterward, and after final
validation; all three SHA256 results must agree and contain only GENERATED.
At the time of those historical measurements, the tool did not open the
map/backing files. The current tool additionally pins them read-only and
performs its own full-range recipe precheck; see the
[current safety contract](ext4-offline-materialization.md#mandatory-recipe-precheck).
The historical timings do not include that added work.

Every physical/logical mapping, extent length, file size, allocation count, and
tree depth must match the precommit inventory. Post-conversion FIEMAP must no
longer report unwritten mappings. Direct file samples must exactly match saved,
nonzero raw-device SHA256 values, including beginning/middle/end, random points,
and all on-disk boundaries where the count is at most 4096. Large cases use
1000 deterministic random samples in addition to fixed points. Validation
repeats after fsck and remount.

FIEMAP can coalesce adjacent on-disk records differently after initialization.
Record-count/length/depth invariants refer to the libext2fs on-disk inventory,
not FIEMAP's presentation. Evidence validation independently compared complete
FIEMAP mappings after merging adjacent, physically contiguous ranges.

Aggregate disk read counters need care. A quiet repeated unwritten read with
zero read-sector delta proves no device reads. A positive delta also counts
extent-tree, journal, or other metadata I/O and **does not prove file-data
reads**. The harness records that case as inconclusive rather than rejecting a
zero-filled unwritten file. It retains separate direct-read latencies and raw
recipe/content observations. No block-address tracing is claimed.

The small normal smoke also tests mounted RW/RO, missing acknowledgement/path,
inode mismatch, directory/symlink/FIFO, sparse/holey/mixed/initialized/nonextent
files, dirty state, replay, and unsupported features. Refusals must submit zero
device writes, preserve the target inventory and back/map charges, and leave
fsck clean after restoring deliberate dirty/feature fixtures. Image tests cover
additional unsupported-filesystem, shared-block, geometry, checksum, and global
allocation-integrity cases.

## Reproduction

Dependencies and build:

```sh
sudo apt-get install libext2fs-dev e2fsprogs util-linux xfsprogs
# Install libublksrv/liburing as described in README.
cmake -S . -B build -G Ninja -DCMAKE_BUILD_TYPE=Release \
    -DCMAKE_CXX_FLAGS=-Werror -DGENBLOCK_PRIVILEGED_TESTS=ON
cmake --build build
ctest --test-dir build -LE privileged --output-on-failure
sudo ctest --test-dir build -L privileged --output-on-failure
```

Make non-default shared-library prefixes visible during privileged invocation.
The tests never automatically elevate privileges. Missing root, ublk, binaries,
or required utilities cause a clear skip (77); operational failures are failures.

Choose an existing storage directory with sufficient physical free space and
an outside results directory. Each results directory must be new:

```sh
STORAGE=/path/to/disposable-storage
OUT=/path/to/new-results-parent
mkdir "$OUT"
sudo python3 tests/ext4_offline_integration.py --run \
    --binary build/genblock --materializer build/procedural-ext4-materialize \
    --storage "$STORAGE" --results "$OUT/normal-1g" \
    --capacity-bytes 1073741824 --file-bytes 67108864 \
    --geometry normal --samples 1000 --negative-tests

sudo python3 tests/ext4_offline_integration.py --run \
    --binary build/genblock --materializer build/procedural-ext4-materialize \
    --storage "$STORAGE" --results "$OUT/bigalloc-64k-1g" \
    --capacity-bytes 1073741824 --file-bytes 67108864 \
    --geometry bigalloc --cluster-bytes 65536 --samples 1000
```

Repeat with 1 MiB clusters (`--cluster-bytes 1048576`), then
8 GiB/1 GiB (`8589934592`/`1073741824`) and
64 GiB/32 GiB (`68719476736`/`34359738368`) in each labeled geometry.

For a normal 1 TiB device, `--file-bytes 0` selects the smaller of safe free
space minus 1 GiB and the per-file limit, rounded to the geometry:

```sh
sudo python3 tests/ext4_offline_integration.py --run \
    --binary build/genblock --materializer build/procedural-ext4-materialize \
    --storage "$STORAGE" --results "$OUT/normal-1t" \
    --capacity-bytes 1099511627776 --file-bytes 0 \
    --geometry normal --samples 1000

# Explicit smaller GENERATED-only bigalloc control, not a silent replacement.
sudo python3 tests/ext4_offline_integration.py --run \
    --binary build/genblock --materializer build/procedural-ext4-materialize \
    --storage "$STORAGE" --results "$OUT/bigalloc-1t-512g" \
    --capacity-bytes 1099511627776 --file-bytes 549755813888 \
    --geometry bigalloc --cluster-bytes 1048576 --samples 1000
```

The near-full bigalloc attempt is reproduced by changing that control's
`--file-bytes` to 0 and choosing a separate new results directory.

For PiB devices, first prepare a **new** sparse XFS container. Use a separate
container for each geometry; do not format an unrelated loop device:

```sh
IMAGE="$OUT/container.xfs"
STORAGE="$OUT/container-mount"
(set -C; : > "$IMAGE")              # refuses an existing path
truncate -s 160G "$IMAGE"
mkdir "$STORAGE"
LOOP=$(sudo losetup --find --show "$IMAGE")
test "$(sudo losetup -n -O BACK-FILE "$LOOP")" = "$(realpath "$IMAGE")"
sudo mkfs.xfs -f -m reflink=0 "$LOOP"
sudo mount "$LOOP" "$STORAGE"

sudo python3 tests/ext4_offline_integration.py --run \
    --binary build/genblock --materializer build/procedural-ext4-materialize \
    --storage "$STORAGE" --host-container-file "$IMAGE" \
    --results "$OUT/normal-1p" --capacity-bytes 1125899906842624 \
    --file-bytes 0 --geometry normal --samples 1000
# In a fresh separate container, use --geometry bigalloc --cluster-bytes 1048576.
```

A PiB filesystem does not permit a PiB regular extent file here: 4K ext4's
observed per-file limit is 16 TiB minus one block. For the bigalloc experiments,
the harness selected file sizes aligned to the filesystem's cluster size, so the
largest tested file was 16 TiB - 1 MiB. The materializer separately requires the
file's extent mappings to cover the file exactly through EOF and enforces its
supported bigalloc alignment constraints. Unaligned bigalloc files were not
tested.

The harness owns a unique temporary directory, checks backend process-start
identity and device identity, checks mounted source identity before unmount,
and cleans its mount, ublk device, and named data/config/map files on exit.
If ownership changes, it refuses destructive cleanup and reports retained
resources. The caller owns the outer container. After the inner harness has
cleaned up, verify the loop's backing identity again, then:

```sh
test "$(sudo losetup -n -O BACK-FILE "$LOOP")" = "$(realpath "$IMAGE")"
sudo umount "$STORAGE"
sudo losetup -d "$LOOP"
rm -- "$IMAGE"
rmdir -- "$STORAGE"
```

Do not remove a retained busy container or stop a device by guessing its ID.

### Individual tool stages

For an already formatted disposable device with a preallocated `/target`,
keep the backend running and cleanly unmount its filesystem:
`CONFIG` must name that running device's genblock definition. Current tool
commands require it; the historical measurements above predate this tool-owned
recipe check.

```sh
sudo umount "$MNT"
sudo e2fsck -fn "$DEV"
sudo ./build/procedural-ext4-materialize inspect --device "$DEV" --path /target \
    --genblock-config "$CONFIG" --json-output "$OUT/inspect.json"
sudo ./build/procedural-ext4-materialize materialize --device "$DEV" --path /target \
    --genblock-config "$CONFIG" --dry-run --json-output "$OUT/dry-run.json"
sudo ./build/procedural-ext4-materialize materialize --device "$DEV" --path /target \
    --genblock-config "$CONFIG" --confirm-offline-metadata-change --json-output "$OUT/materialization.json"
sudo e2fsck -fn "$DEV"
sudo mount -t ext4 -o noinit_itable,noatime "$DEV" "$MNT"
sudo filefrag -v "$MNT/target"
sudo dd if="$MNT/target" bs=4096 count=1 iflag=direct status=none | sha256sum
```

That one hash is not full validation. Use the integration harness for recorded
FIEMAP-derived raw samples and exact comparisons at multiple offsets, fsck,
repeat remount, full recipe scans, timings, and verified owned-device shutdown.
Manual cleanup requires clean unmount and stopping only the recorded ID of
your own genblock device.

## Measured results

Results are published with sanitized command/timing/allocation evidence under
`tests/results/ext4-offline-materialization/`. Complete extent inventories can
be large; any published reduction is explicitly identified as a summary with
counts, digests, and representative records, not an actionable manifest.

### Capacity/file ladder

All 13 successful configurations passed unchanged physical mappings, allocation
counts, entirely GENERATED target recipes, three fsck checks, and both remount
sample validations. Depth is the actual on-disk extent-tree depth. Times below
are seconds; conversion excludes the separately timed safety preflight.

| Device | Geometry | File | Extents / depth | fallocate | Conversion | Outcome |
|---|---|---|---:|---:|---:|---|
| 1 GiB | normal | 64 MiB | 1 / 0 | 0.002590 | 0.002239 | pass, negative suite |
| 8 GiB | normal | 1 GiB | 15 / 1 | 0.003459 | 0.002246 | pass |
| 64 GiB | normal | 32 GiB | 482 / 1 | 0.031507 | 0.005936 | pass |
| 1 GiB | bigalloc 64 KiB | 64 MiB | 1 / 0 | 0.002626 | 0.001880 | pass |
| 8 GiB | bigalloc 64 KiB | 1 GiB | 9 / 1 | 0.003230 | 0.002023 | pass |
| 64 GiB | bigalloc 64 KiB | 32 GiB | 282 / 1 | 0.026306 | 0.004205 | pass |
| 1 GiB | bigalloc 1 MiB | 64 MiB | 1 / 0 | 0.002666 | 0.001949 | pass |
| 8 GiB | bigalloc 1 MiB | 1 GiB | 10 / 1 | 0.003339 | 0.002105 | pass |
| 64 GiB | bigalloc 1 MiB | 32 GiB | 274 / 1 | 0.025745 | 0.004357 | pass |
| 1 TiB | normal | 1042235895808 B | 14875 / 2 | 0.902343 | 0.176204 | pass |
| 1 TiB | bigalloc 1 MiB | 1038013693952 B | 8280 / 2 | 0.708064 | not attempted | ZERO-tail prerequisite failure |
| 1 TiB | bigalloc 1 MiB, diagnostic | same | 8280 / 2 | 0.710450 | not attempted | same failure, raw ZERO confirmed |
| 1 TiB | bigalloc 1 MiB, tail diagnostic | same | 8280 / 2 | 0.708362 | not attempted | same failure, creation/mkfs tail states recorded |
| 1 TiB | bigalloc 1 MiB, smaller control | 512 GiB | 4387 / 2 | 0.376491 | 0.053392 | pass |
| 1 PiB | normal, original attempt | 16 TiB - 4 KiB | not inventoried | 24.320834 | not attempted | aggregate-counter measurement failure |
| 1 PiB | normal, corrected collector | 16 TiB - 4 KiB | 255929 / 2 | 22.498151 | 4.744710 | pass |
| 1 PiB | bigalloc 1 MiB | 16 TiB - 1 MiB | 140287 / 2 | 12.295153 | 1.777590 | pass |

### Principal operation timings

The normal 1 TiB file is about 970.66 GiB; the failed bigalloc file was about
966.7 GiB. Neither can be a full TiB file on a TiB filesystem once metadata and
reserved space are accounted for.
The medium controls have different file sizes; use the matched small ladder and
the two nearly 16 TiB PiB cases for like-sized normal/bigalloc comparisons.

| Device / geometry | create/truncate | fallocate | fsync | Inspect command | Dry-run command | Materialize command | Internal conversion |
|---|---:|---:|---:|---:|---:|---:|---:|
| 1 TiB normal | 0.000176 | 0.902343 | 0.000162 | 0.145827 | 0.154166 | 0.337796 | 0.176204 |
| 1 TiB bigalloc, 512 GiB file | 0.000172 | 0.376491 | 0.000138 | 0.013609 | 0.015956 | 0.073176 | 0.053392 |
| 1 PiB normal | 0.000201 | 22.498151 | 0.000246 | 86.216906 | 86.218089 | 93.160665 | 4.744710 |
| 1 PiB bigalloc | 0.000181 | 12.295153 | 0.000167 | 3.236143 | 3.287061 | 5.144559 | 1.777590 |

The tiny fsync values are file synchronization times, not a claim that all
filesystem checkpoint writes have reached the backing files. Physical charges
continued growing through clean unmount. Storage comparisons therefore use the
stable **before-materialize** checkpoint after unmount and read-only checks.

| Device / geometry | Tool preflight | fsck before | fsck after | fsck final | Mount | Remount | Post-conversion samples | Repeat samples |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| 1 TiB normal | 0.127370 | 0.136368 | 0.137978 | 0.139582 | 0.013620 | 0.014686 | 0.207700 | 0.213848 |
| 1 TiB bigalloc, 512 GiB file | 0.005369 | 0.010009 | 0.010743 | 0.009982 | 0.004632 | 0.005289 | 0.223096 | 0.227922 |
| 1 PiB normal | 84.821200 | 85.874359 | 85.187254 | 85.668341 | 9.719583 | 9.733916 | 0.232436 | 0.317513 |
| 1 PiB bigalloc | 3.125240 | 3.401894 | 3.144762 | 3.158775 | 0.039350 | 0.044033 | 0.600682 | 0.636498 |

All fsck exit statuses were 0. Sample-stage times include two direct reads per
sample and counter collection, not just one read syscall. Per-read latency
distributions are preserved in the evidence summaries.

| Device / geometry | Command user CPU | Command system CPU | Maximum RSS (KiB) | Requested metadata bytes | Device metadata bytes | Target data-block writes |
|---|---:|---:|---:|---:|---:|---:|
| 1 TiB normal | 0.24 | 0.10 | 10760 | 60928020 | 192512 | 0 |
| 1 TiB bigalloc, 512 GiB file | 0.04 | 0.02 | 6676 | 17969172 | 65536 | 0 |
| 1 PiB normal | 86.56 | 51.98 | 1098480 | 1048285208 | 3096576 | 0 |
| 1 PiB bigalloc | 4.66 | 0.70 | 89984 | 574615576 | 1703936 | 0 |

CPU/RSS are GNU time's command measurements, including child preflight activity.
Requested and device-issued metadata volumes differ because repeated writes to
the same leaf are buffered/coalesced. Apparent metadata materialization rates
were 5.380 and 9.365 TiB/s for the medium controls, and 3.372 and 9.001 TiB/s
for the normal/bigalloc PiB cases. These are not data-write bandwidth numbers.

### Allocation and host-storage costs

Values below are bytes immediately before conversion. Backing/map values were
identical afterward and at final validation. Filesystem allocation includes the
file's data and extent-tree allocation, including whole bigalloc metadata
clusters; it is not host physical consumption.

| Device / geometry | File filesystem allocation | Backing physical | Map physical | Preallocation workflow backing+map growth | Conversion backing+map growth |
|---|---:|---:|---:|---:|---:|
| 1 TiB normal | 1042236080128 | 66883584 | 3264512 | 63074304 | 0 |
| 1 TiB bigalloc, 512 GiB file | 549770493952 | 368640 | 86016 | 294912 | 0 |
| 1 PiB normal | 17592189136896 | 4854771712 | 3234447360 | 1083772928 | 0 |
| 1 PiB bigalloc | 17592620154880 | 22593536 | 14323712 | 9318400 | 0 |

The preallocation workflow delta is relative to the post-mkfs baseline and
includes mount/file creation/metadata checkpointing, not just one syscall.
The measured logical-bytes/incremental-backing+map-byte ratios were about
16524:1, 1864135:1, 16232:1, and 1887898:1 respectively. They characterize this
synthetic device and allocation metadata, **not storage compression**.

| PiB geometry | Outer container after mkfs | Before conversion | After/final | Preallocation workflow growth | Conversion growth | Logical bytes / preallocation container growth |
|---|---:|---:|---:|---:|---:|---:|
| normal | 7105273856 | 8213794816 | 8213794816 | 1108520960 | 0 | 15870:1 |
| bigalloc 1 MiB | 111685632 | 120975360 | 121286656 | 9289728 | 311296 | 1893724:1 |

Fresh XFS containers initially charged 84226048 bytes. Do not add outer-container
and inner-file charges: they are different views of the same storage. The
bigalloc container grew another 304 KiB during conversion despite unchanged
backing/map charges; that additional host-layer allocation is measured, not
attributed to a particular journal or metadata block. Neither case wrote file
data to explain its logical size.

### Dedicated 1 PiB conclusion

Both **1 PiB filesystems** passed offline conversion, fsck, and ordinary ext4
read/remount validation. A single file was limited to **17592186040320 bytes**
normally and **17592184995840 bytes** with the selected cluster-aligned bigalloc
geometry. A PiB-sized single file was not demonstrated or claimed.

Normal formatting took 109.960 s in this additional run; bigalloc took 0.423 s.
Their post-format backing/map charges were respectively 3771199488/3234246656
and 14868480/12730368 bytes. With the large initialized file, those totals grew
to about **7.534 GiB** normal and **35.207 MiB** bigalloc.

The metadata transitions themselves took **4.745 s** and **1.778 s**. The actual
commands, including mandatory safety preflight, took **93.161 s** and **5.145 s**.
No target data-block writes occurred; every target recipe remained GENERATED.
Complete target-recipe scans covered 4294967295 and 4294967040 bytes respectively
at each of three checkpoints, not the entire 256 GiB device map.

The normal case verified 1003 distributed raw/file samples; the bigalloc case
verified 2797, including manageable mapping boundaries. All matched again
after fsck and remount. Unwritten file samples were zero initially.
For normal ext4, 888 repeated windows had zero aggregate read sectors and
115 were counter-inconclusive; all 2797 bigalloc windows had zero sectors.
The latter counts must not be reinterpreted as address-level tracing.

Bigalloc materially reduced formatting/storage/checking costs and reduced this
file's on-disk extent count. It did not abolish per-record extent conversion or
the ordinary-ext4 single-file limit. Normal PiB inspection and dry-run each took
about 86 s because they include full integrity checks; that safety cost is a
practical scaling finding, not hidden in an apparent throughput claim.

### Failures and interpretation

The near-full 1 TiB / 1 MiB bigalloc file was 1038013693952 bytes.
It formatted, preallocated, read zero, and passed pre-conversion fsck, but its
allocation included the final device block with recipe ZERO (02), not GENERATED.
Repeated diagnosis recorded the final 16 map bytes changing from 0 at creation
to 2 immediately after mkfs, unchanged by fallocate. Raw bytes were zero.
e2fsprogs 1.47.0's
[mke2fs](https://github.com/tytso/e2fsprogs/blob/v1.47.0/misc/mke2fs.c)
clears the final 64 KiB to remove old end-device metadata; `nodiscard` does not
suppress that separate zeroing operation.
The final diagnostic charged 585728 backing bytes and 126976 map bytes at
failure. No conversion was attempted. The 512 GiB control passed without recipe
resetting. This is an experimental dataset prerequisite, not a driver, ext4
addressing, or libext2fs conversion limit.

The original normal PiB attempt stopped in a checker which conflated nonzero
file data with any aggregate device read-sector increase. The counter includes
metadata reads and cannot identify target data I/O. The collector was corrected,
with unprivileged regression tests; the original failure is retained.
File data must still be zero, and later raw/recipe/post-conversion checks remain
strict.

No earlier capacity result is replaced by these additional runs.

## Build, tests, provenance, and cleanup

Final release and ASan/UBSan builds passed all five ordinary CTest entries,
including **36 image tests**. The explicitly disabled optional-tool build
passed all four core entries. Final real-Linux `-Werror` validation passed all
eight entries, including the existing ublk integration, file-allocation smoke,
and offline conversion/negative smoke. Four focused read-counter regression
tests cover quiet zero reads, metadata-counter ambiguity, actual nonzero
failure, and removal of phase-specific flags from initialized-read records.

The image tests check full-file data-byte preservation, allowed metadata-block
changes, mapping/count invariants, inode/extent checksums, neighboring inodes,
deep external trees, bigalloc, nonmutating inspection/dry-run/refusals, global
integrity failures, default block-device-only input, and explicit fixture-mode
ownership/loop checks.

The recorded ladder source hashes and final source hashes are both published.
Late pinned-FD/hardlink and diagnostic-bookkeeping hardening was additionally
verified by the final image suite and real-device smoke; it did not change the
metadata-transition algorithm. Large legacy sample snapshots can retain a
no-reads flag from their earlier unwritten-read phase; use `zero_samples` and
the explicit counter summary for that evidence, not the later initialized-read
counter field.

All case shutdowns succeeded. Task-owned mounts, backends, loop containers,
temporary staging, and temporary access were removed after retaining evidence.
The core engine/request/CLI/ublk source hashes remained unchanged. Final
validation and cleanup records accompany the result summaries.

## Limits and validation scope

This tests one kernel, toolchain, filesystem profile, and synchronous driver
configuration. It does not test production workloads, power loss, torn writes,
malicious administrators, concurrent raw writers, crash rollback, or arbitrary
feature combinations. Sampled data checks are not a full 16 TiB file scan;
recipe checks do cover every allocated data block. There is no data-block
address trace for aggregate-counter-inconclusive zero reads.

The filesystem must be offline, but the procedural block backend must remain
online during conversion. Stop/start generator persistence is covered by the
existing engine tests; these new large-file cases specifically prove fsck and
unmount/remount persistence, not an additional large-file backend-restart test.
