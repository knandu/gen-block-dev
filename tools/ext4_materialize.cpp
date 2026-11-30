// Experimental offline metadata tooling. No e2fsprogs implementation is copied.
#include <ext2fs/ext2fs.h>
#include <ext2fs/ext3_extents.h>
#include "genblock/engine.hpp"
#ifdef GENBLOCK_WITH_UBLK
#include <ublksrv.h>
#endif

#include <algorithm>
#include <array>
#include <cerrno>
#include <charconv>
#include <chrono>
#include <cstddef>
#include <cstdio>
#include <cstdlib>
#include <cstring>
#include <ctime>
#include <filesystem>
#include <fcntl.h>
#include <iomanip>
#include <iostream>
#include <linux/fs.h>
#include <linux/loop.h>
#include <map>
#include <memory>
#include <set>
#include <sstream>
#include <stdexcept>
#include <string>
#include <sys/file.h>
#include <sys/ioctl.h>
#include <sys/stat.h>
#include <sys/sysmacros.h>
#include <sys/wait.h>
#include <type_traits>
#include <unistd.h>
#include <vector>

namespace {

using Clock = std::chrono::steady_clock;
constexpr uint64_t block_bytes = 4096;
constexpr size_t extent_limit = 2000000;

void check(errcode_t result, const char* action) {
    if (result) throw std::runtime_error(std::string(action) + ": " + error_message(result));
}
void system_check(bool good, const char* action) {
    if (!good) throw std::runtime_error(std::string(action) + ": " + std::strerror(errno));
}

class Fd {
public:
    explicit Fd(int value) : value_(value) { system_check(value >= 0, "open"); }
    ~Fd() { ::close(value_); }
    Fd(const Fd&) = delete;
    Fd& operator=(const Fd&) = delete;
    int get() const { return value_; }
private:
    int value_;
};

struct Options {
    std::string command, device, path, output, config;
    ext2_ino_t inode = 0;
    bool confirm = false, dry = false, verbose = false, image = false;
    bool dictionary = false, written = false, zero = false;
    std::vector<std::string> arguments;
};

uint64_t number(const std::string& text) {
    uint64_t value = 0;
    const auto [end, error] = std::from_chars(text.data(), text.data() + text.size(), value);
    if (error != std::errc{} || end != text.data() + text.size() || value == 0)
        throw std::invalid_argument("expected a positive decimal integer");
    return value;
}

Options options(int argc, char** argv) {
    if (argc < 2) throw std::invalid_argument("use --help");
    Options result;
    result.command = argv[1];
    if (result.command != "inspect" && result.command != "materialize")
        throw std::invalid_argument("expected inspect or materialize");
    std::set<std::string> seen;
    for (int i = 0; i < argc; ++i) {
        result.arguments.emplace_back(argv[i]);
        if (std::any_of(result.arguments.back().begin(), result.arguments.back().end(),
                        [](unsigned char c) { return c < 32 || c >= 127; }))
            throw std::invalid_argument("initial implementation requires printable ASCII arguments");
    }
    for (int i = 2; i < argc; ++i) {
        const std::string arg = argv[i];
        if (!seen.insert(arg).second) throw std::invalid_argument("duplicate option " + arg);
        if (arg == "--confirm-offline-metadata-change") result.confirm = true;
        else if (arg == "--dry-run") result.dry = true;
        else if (arg == "--verbose") result.verbose = true;
        else if (arg == "--allow-dictionary") result.dictionary = true;
        else if (arg == "--allow-written-i-know-this-may-expose-old-data") result.written = true;
        else if (arg == "--allow-zero-i-know-this-is-not-generated") result.zero = true;
        else {
            if (++i == argc) throw std::invalid_argument("missing value for " + arg);
            const std::string value = argv[i];
            if (arg == "--device" || arg == "--image") {
                if (!result.device.empty()) throw std::invalid_argument("choose --device or --image, not both");
                result.device = value;
                result.image = arg == "--image";
            }
            else if (arg == "--path") result.path = value;
            else if (arg == "--json-output") result.output = value;
            else if (arg == "--genblock-config") result.config = value;
            else if (arg == "--inode") {
                const auto ino = number(value);
                if (ino > UINT32_MAX) throw std::invalid_argument("inode exceeds 32 bits");
                result.inode = static_cast<ext2_ino_t>(ino);
            } else throw std::invalid_argument("unknown option " + arg);
        }
    }
    if (result.device.empty() || (result.path.empty() && !result.inode))
        throw std::invalid_argument("--device and --path or --inode are required");
    if (result.command == "inspect" && (result.dry || result.confirm))
        throw std::invalid_argument("inspect does not accept mutation options");
    if (result.command == "materialize" && !result.dry && !result.confirm)
        throw std::invalid_argument("--confirm-offline-metadata-change is required");
    if (!result.image && result.config.empty())
        throw std::invalid_argument("--genblock-config is required for device recipe validation");
    if (result.config.empty() && (result.dictionary || result.written || result.zero))
        throw std::invalid_argument("recipe overrides require --genblock-config");
    return result;
}

std::string quote(const std::string& value) {
    std::ostringstream out;
    out << '"';
    for (unsigned char c : value) {
        if (c == '"' || c == '\\') out << '\\' << static_cast<char>(c);
        else if (c < 32 || c >= 127)
            out << "\\u00" << std::hex << std::setw(2) << std::setfill('0') << unsigned(c);
        else out << static_cast<char>(c);
    }
    out << '"';
    return out.str();
}

struct Range {
    uint64_t first, length;
    auto operator<=>(const Range&) const = default;
};
struct Extent {
    uint64_t logical, physical;
    uint32_t length;
    bool unwritten;
    auto operator<=>(const Extent&) const = default;
};

// The public I/O-manager interface guards every library write. Only previously
// inventoried metadata is permitted; allocation bitmaps and file data are not.
struct Audit {
    struct_io_manager manager{};
    std::vector<Range> allowed;
    Range inode_page{};
    Range inode_window{};
    std::vector<unsigned char> original_inode_page;
    bool enabled = false;
    errcode_t failure = 0;
    uint64_t requested_bytes = 0;
    uint64_t write_calls = 0;
    static Audit* opening;

    Audit() {
        manager = *unixfd_io_manager;
        manager.name = "metadata-only guard";
        manager.open = open;
        manager.write_blk = write32;
        manager.write_blk64 = write64;
        manager.write_byte = write_byte;
        manager.discard = refuse_range;
        manager.zeroout = refuse_range;
    }
    // app_data belongs to libext2fs (it stores the filesystem handle there).
    // The manager is our first member, so its address identifies its guard.
    static Audit& from(io_channel channel) { return *reinterpret_cast<Audit*>(channel->manager); }
    static errcode_t open(const char* name, int flags, io_channel* channel) {
        // unixfd_io_manager takes ownership, including closing the descriptor.
        // Keep the original exclusive claim alive across every library reopen.
        const int owned = ::fcntl(std::atoi(name), F_DUPFD_CLOEXEC, 0);
        if (owned < 0) return errno;
        char descriptor[32];
        std::snprintf(descriptor, sizeof(descriptor), "%d", owned);
        const auto error = unixfd_io_manager->open(descriptor, flags, channel);
        if (!error) {
            (*channel)->manager = &opening->manager;
        } else ::close(owned);
        return error;
    }
    bool permits(uint64_t offset, uint64_t length, const void* data) {
        if (!enabled || !length || offset > UINT64_MAX - length) return false;
        const auto it = std::upper_bound(allowed.begin(), allowed.end(), offset,
            [](uint64_t pos, const Range& range) { return pos < range.first; });
        if (it == allowed.begin()) return false;
        const auto& range = *std::prev(it);
        if (!(offset >= range.first && length <= range.length &&
              offset - range.first <= range.length - length)) return false;
        // libext2fs writes an entire inode-table page. Other inodes sharing that
        // page are outside this operation, even though the page is whitelisted.
        if (offset < inode_page.first + inode_page.length && inode_page.first < offset + length) {
            const auto* bytes = static_cast<const unsigned char*>(data);
            for (uint64_t i = 0; i < length; ++i) {
                const auto position = offset + i;
                if (position >= inode_page.first && position < inode_page.first + inode_page.length &&
                    (position < inode_window.first || position >= inode_window.first + inode_window.length) &&
                    bytes[i] != original_inode_page[position - inode_page.first]) return false;
            }
        }
        return true;
    }
    errcode_t record(errcode_t error, uint64_t bytes) {
        if (error && !failure) failure = error;
        if (!error) { requested_bytes += bytes; ++write_calls; }
        return error;
    }
    static errcode_t write64(io_channel channel, unsigned long long block, int count, const void* data) {
        auto& audit = from(channel);
        const auto size = static_cast<uint64_t>(channel->block_size);
        const uint64_t bytes = count < 0 ? static_cast<uint64_t>(-static_cast<int64_t>(count))
                                        : static_cast<uint64_t>(count) * size;
        if (block > UINT64_MAX / size || !audit.permits(block * size, bytes, data))
            return audit.record(EPERM, 0);
        return audit.record(unixfd_io_manager->write_blk64(channel, block, count, data), bytes);
    }
    static errcode_t write32(io_channel channel, unsigned long block, int count, const void* data) {
        return write64(channel, block, count, data);
    }
    static errcode_t write_byte(io_channel channel, unsigned long offset, int count, const void* data) {
        auto& audit = from(channel);
        if (count <= 0 || !audit.permits(offset, static_cast<uint64_t>(count), data))
            return audit.record(EPERM, 0);
        return audit.record(unixfd_io_manager->write_byte(channel, offset, count, data),
                            static_cast<uint64_t>(count));
    }
    static errcode_t refuse_range(io_channel channel, unsigned long long, unsigned long long) {
        return from(channel).record(EPERM, 0);
    }
    void verify() const { check(failure, "metadata I/O guard"); }
};
static_assert(std::is_standard_layout_v<Audit> && offsetof(Audit, manager) == 0);
Audit* Audit::opening = nullptr;

class Filesystem {
public:
    ext2_filsys fs = nullptr;
    Audit audit;
    Filesystem(int fd, bool write) {
        Audit::opening = &audit;
        // The descriptor pins device identity. No path reopening, checksum
        // suppression, forced feature support, or journal replay is used.
        check(ext2fs_open(std::to_string(fd).c_str(), EXT2_FLAG_64BITS |
                         (write ? EXT2_FLAG_RW : 0), 0, 0, &audit.manager, &fs), "open ext4");
        try {
            check(fs->io->manager->set_option(fs->io, "cache", "off"), "disable library write cache");
        } catch (...) {
            ext2fs_free(fs);
            fs = nullptr;
            throw;
        }
    }
    ~Filesystem() { if (fs) ext2fs_free(fs); }
    Filesystem(const Filesystem&) = delete;
    Filesystem& operator=(const Filesystem&) = delete;
    void close() {
        check(ext2fs_close_free(&fs), "close and flush ext4");
        audit.verify();
    }
};

class Extents {
public:
    ext2_extent_handle_t handle = nullptr;
    Extents(ext2_filsys fs, ext2_ino_t ino) {
        check(ext2fs_extent_open(fs, ino, &handle), "open extent tree");
    }
    ~Extents() { ext2fs_extent_free(handle); }
    Extents(const Extents&) = delete;
    Extents& operator=(const Extents&) = delete;
};

struct Report {
    std::string uuid, status = "inspected", file_type = "unknown";
    ext2_ino_t inode = 0;
    uint32_t generation = 0, block_size = 0, cluster_size = 0, flags = 0, depth = 0;
    uint16_t clean_state = 0;
    bool journal = false, recovery = false, bigalloc = false;
    uint64_t size = 0, blocks512 = 0, holes = 0, free_blocks = 0, free_inodes = 0;
    double preflight_seconds = 0, conversion_seconds = 0;
    uint64_t metadata_bytes = 0, metadata_calls = 0;
    std::vector<Extent> extents;
    std::vector<uint32_t> inode_bytes;
    std::vector<Range> metadata;
    Range inode_page{}, inode_window{};
    std::vector<std::string> reasons;
    std::map<std::string, bool> checks;
    bool recipes_checked = false;
    uint32_t device_block_size = 0;
    std::array<uint64_t, 256> recipes {};
};

void bind_definition(const genblock::RecipeReader& recipes, int fd, const struct stat& identity) {
    uint64_t size = 0;
    int logical = 0;
    system_check(::ioctl(fd, BLKGETSIZE64, &size) == 0 &&
                 ::ioctl(fd, BLKSSZGET, &logical) == 0, "read device geometry");
    if (size != recipes.config().capacity() || logical != static_cast<int>(recipes.config().block_size))
        throw std::runtime_error("genblock definition does not match device geometry");
#ifdef GENBLOCK_WITH_UBLK
    const auto name = std::filesystem::canonical("/sys/dev/block/" +
        std::to_string(major(identity.st_rdev)) + ":" + std::to_string(minor(identity.st_rdev))).filename().string();
    if (!name.starts_with("ublkb")) throw std::runtime_error("recipe validation requires a whole ublk device");
    const auto id = genblock::parse_number(name.substr(5));
    if (id > INT32_MAX) throw std::runtime_error("invalid ublk device ID");
    ublksrv_dev_data data {};
    data.dev_id = static_cast<int>(id);
    std::unique_ptr<ublksrv_ctrl_dev, decltype(&ublksrv_ctrl_deinit)>
        control(ublksrv_ctrl_init(&data), &ublksrv_ctrl_deinit);
    if (!control || ublksrv_ctrl_get_info(control.get()) < 0 ||
        !recipes.held_by(ublksrv_ctrl_get_dev_info(control.get())->ublksrv_pid))
        throw std::runtime_error("definition is not held by this device's kernel-reported backend");
#else
    (void)identity;
    throw std::runtime_error("device recipe validation requires a build with libublksrv");
#endif
}

void recipe_precheck(const genblock::RecipeReader& reader, const Options& opts, Report& report) {
    report.recipes.fill(0);
    report.device_block_size = reader.config().block_size;
    report.recipes_checked = true;
    std::array<uint8_t, 64 * 1024> states {};
    for (const auto& extent : report.extents) {
        if (extent.physical > reader.config().capacity() / report.block_size ||
            extent.length > reader.config().capacity() / report.block_size - extent.physical)
            throw std::runtime_error("file extent exceeds genblock capacity");
        const auto ratio = report.block_size / reader.config().block_size;
        if (!ratio || report.block_size % reader.config().block_size)
            throw std::runtime_error("filesystem blocks must be whole device blocks");
        uint64_t first = extent.physical * ratio, remaining = uint64_t(extent.length) * ratio;
        while (remaining) {
            const auto count = static_cast<size_t>(std::min<uint64_t>(remaining, states.size()));
            reader.read_states(first, {states.data(), count});
            for (size_t i = 0; i < count; ++i) ++report.recipes[states[i]];
            first += count;
            remaining -= count;
        }
    }
    bool passed = true;
    for (size_t state = 0; state < report.recipes.size(); ++state) {
        if (!report.recipes[state]) continue;
        const bool allowed = state == 0 || (state == 1 && opts.written) || (state == 2 && opts.zero) ||
            (state >= 8 && opts.dictionary && state - 8 < reader.config().dictionaries.size());
        if (!allowed) {
            passed = false;
            report.reasons.push_back("disallowed target recipe " + std::to_string(state) +
                                     ": " + std::to_string(report.recipes[state]) + " device blocks");
        }
    }
    report.checks["all target device blocks have explicitly allowed recipes"] = passed;
}

void unattached_image(const struct stat& target) {
    for (const auto& entry : std::filesystem::directory_iterator("/sys/block")) {
        if (!entry.path().filename().string().starts_with("loop") ||
            !std::filesystem::exists(entry.path() / "loop")) continue;
        // Kernel device/inode identity is authoritative, not a backing pathname
        // which might be escaped, renamed, or from another mount namespace.
        Fd loop(::open(("/dev/" + entry.path().filename().string()).c_str(), O_RDONLY | O_CLOEXEC));
        loop_info64 info{};
        system_check(::ioctl(loop.get(), LOOP_GET_STATUS64, &info) == 0, "identify active loop");
        if (info.lo_device == target.st_dev && info.lo_inode == target.st_ino)
            throw std::runtime_error("image is attached to a loop device; use an offline device instead");
    }
}

void offline(const std::string& path, int fd, const struct stat& identity) {
    struct stat pinned{};
    system_check(::fstat(fd, &pinned) == 0, "verify pinned device identity");
    if (pinned.st_dev != identity.st_dev || pinned.st_ino != identity.st_ino ||
        pinned.st_rdev != identity.st_rdev || pinned.st_mode != identity.st_mode ||
        pinned.st_uid != identity.st_uid || pinned.st_gid != identity.st_gid)
        throw std::runtime_error("opened device differs from the selected pathname");
    if (S_ISREG(identity.st_mode)) {
        system_check(::flock(fd, LOCK_EX | LOCK_NB) == 0, "lock offline image");
        if (pinned.st_nlink != 1) throw std::runtime_error("image must have exactly one hard link");
        unattached_image(identity);
    }
    int flags = 0;
    check(ext2fs_check_if_mounted(path.c_str(), &flags), "check mounted filesystem");
    if (flags & (EXT2_MF_MOUNTED | EXT2_MF_SWAP))
        throw std::runtime_error("mounted filesystem or swap: offline operation refused");
    struct stat current{};
    system_check(::stat(path.c_str(), &current) == 0, "recheck device identity");
    if (current.st_dev != identity.st_dev || current.st_ino != identity.st_ino ||
        current.st_rdev != identity.st_rdev)
        throw std::runtime_error("device pathname changed");
}

std::vector<uint32_t> inode_bytes(ext2_filsys fs, ext2_ino_t ino) {
    const auto size = static_cast<size_t>(EXT2_INODE_SIZE(fs->super));
    if (size < sizeof(ext2_inode) || size > block_bytes || size % sizeof(uint32_t))
        throw std::runtime_error("unsupported inode size");
    std::vector<uint32_t> bytes(size / sizeof(uint32_t));
    check(ext2fs_read_inode_full(fs, ino, reinterpret_cast<ext2_inode*>(bytes.data()),
                               static_cast<int>(size)), "read/check inode");
    return bytes;
}

ext2_ino_t resolve(ext2_filsys fs, const Options& opts) {
    ext2_ino_t ino = EXT2_ROOT_INO;
    if (!opts.path.empty()) {
        if (opts.path.front() != '/' || (opts.path.size() > 1 && opts.path.back() == '/'))
            throw std::invalid_argument("use an absolute internal path without a trailing slash");
        size_t start = 1;
        while (start < opts.path.size()) {
            const auto end = opts.path.find('/', start);
            const auto part = opts.path.substr(start, end - start);
            if (part.empty() || part == "." || part == ".." || part.size() > 255 ||
                std::any_of(part.begin(), part.end(), [](unsigned char c) { return c < 32 || c >= 127; }))
                throw std::invalid_argument("ambiguous/unsupported internal path component");
            auto parent = inode_bytes(fs, ino);
            const auto* inode = reinterpret_cast<const ext2_inode*>(parent.data());
            if (!LINUX_S_ISDIR(inode->i_mode) ||
                inode->i_flags & (EXT4_ENCRYPT_FL | EXT4_CASEFOLD_FL | EXT4_INLINE_DATA_FL))
                throw std::runtime_error("unsupported path parent; symlinks are not followed");
            check(ext2fs_lookup(fs, ino, part.c_str(), static_cast<int>(part.size()), nullptr, &ino),
                  "lookup internal path");
            if (end == std::string::npos) break;
            start = end + 1;
        }
        if (opts.inode && opts.inode != ino) throw std::runtime_error("path/inode mismatch");
    } else ino = opts.inode;
    if (ino == 0 || ino > fs->super->s_inodes_count) throw std::runtime_error("invalid inode");
    return ino;
}

void inventory(ext2_filsys fs, Report& report) {
    Extents tree(fs, report.inode);
    ext2_extent_info info{};
    check(ext2fs_extent_get_info(tree.handle, &info), "extent-tree information");
    if (info.max_depth < 0 || info.max_depth > 5) throw std::runtime_error("unsupported extent depth");
    report.depth = static_cast<uint32_t>(info.max_depth);
    ext2fs_extent item{};
    auto error = ext2fs_extent_get(tree.handle, EXT2_EXTENT_ROOT, &item);
    std::set<uint64_t> nodes;
    while (!error) {
        if (item.e_flags & EXT2_EXTENT_FLAGS_LEAF) {
            if (!item.e_len || item.e_pblk < fs->super->s_first_data_block ||
                item.e_pblk >= ext2fs_blocks_count(fs->super) ||
                item.e_len > ext2fs_blocks_count(fs->super) - item.e_pblk)
                throw std::runtime_error("invalid physical extent range");
            report.extents.push_back({item.e_lblk, item.e_pblk, item.e_len,
                                       bool(item.e_flags & EXT2_EXTENT_FLAGS_UNINIT)});
            if (report.extents.size() > extent_limit) throw std::runtime_error("extent inventory exceeds 2000000 entries");
        } else if (!(item.e_flags & EXT2_EXTENT_FLAGS_SECOND_VISIT)) {
            if (item.e_pblk >= ext2fs_blocks_count(fs->super) || !nodes.insert(item.e_pblk).second)
                throw std::runtime_error("shared/invalid extent-tree node");
            check(ext2fs_extent_get_info(tree.handle, &info), "extent-node level");
            // Only leaf blocks can change. Index blocks must remain untouched.
            if (info.curr_level + 1 == info.max_depth)
                report.metadata.push_back({item.e_pblk * fs->blocksize, fs->blocksize});
        }
        error = ext2fs_extent_get(tree.handle, EXT2_EXTENT_NEXT, &item);
    }
    if (error != EXT2_ET_EXTENT_NO_NEXT) check(error, "walk/check extent tree");
}

Report inspect(ext2_filsys fs, const Options& opts) {
    Report report;
    auto* sb = fs->super;
    std::ostringstream uuid;
    for (size_t i = 0; i < 16; ++i) {
        if (i == 4 || i == 6 || i == 8 || i == 10) uuid << '-';
        uuid << std::hex << std::setw(2) << std::setfill('0') << unsigned(sb->s_uuid[i]);
    }
    report.uuid = uuid.str();
    report.block_size = fs->blocksize;
    report.bigalloc = ext2fs_has_feature_bigalloc(sb);
    if (fs->cluster_ratio_bits < 0 || fs->cluster_ratio_bits > 8)
        throw std::runtime_error("unsupported cluster ratio");
    report.cluster_size = fs->blocksize << fs->cluster_ratio_bits;
    report.clean_state = sb->s_state;
    report.journal = ext2fs_has_feature_journal(sb);
    report.recovery = ext2fs_has_feature_journal_needs_recovery(sb);
    report.free_blocks = ext2fs_free_blocks_count(sb);
    report.free_inodes = sb->s_free_inodes_count;
    auto reject = [&](bool bad, const char* why) {
        auto [it, inserted] = report.checks.emplace(why, !bad);
        if (!inserted) it->second = it->second && !bad;
        if (bad) report.reasons.emplace_back(why);
    };
    constexpr uint32_t compat = EXT3_FEATURE_COMPAT_HAS_JOURNAL | EXT2_FEATURE_COMPAT_EXT_ATTR |
        EXT2_FEATURE_COMPAT_RESIZE_INODE | EXT2_FEATURE_COMPAT_DIR_INDEX | EXT4_FEATURE_COMPAT_SPARSE_SUPER2;
    constexpr uint32_t incompat = EXT2_FEATURE_INCOMPAT_FILETYPE | EXT2_FEATURE_INCOMPAT_META_BG |
        EXT3_FEATURE_INCOMPAT_EXTENTS | EXT4_FEATURE_INCOMPAT_64BIT | EXT4_FEATURE_INCOMPAT_FLEX_BG |
        EXT4_FEATURE_INCOMPAT_CSUM_SEED | EXT3_FEATURE_INCOMPAT_RECOVER;
    constexpr uint32_t ro = EXT2_FEATURE_RO_COMPAT_SPARSE_SUPER | EXT2_FEATURE_RO_COMPAT_LARGE_FILE |
        EXT4_FEATURE_RO_COMPAT_HUGE_FILE | EXT4_FEATURE_RO_COMPAT_GDT_CSUM |
        EXT4_FEATURE_RO_COMPAT_DIR_NLINK | EXT4_FEATURE_RO_COMPAT_EXTRA_ISIZE |
        EXT4_FEATURE_RO_COMPAT_BIGALLOC | EXT4_FEATURE_RO_COMPAT_METADATA_CSUM;
    reject(sb->s_feature_compat & ~compat, "unsupported compatible filesystem features");
    reject(sb->s_feature_incompat & ~incompat, "unsupported incompatible filesystem features");
    reject(sb->s_feature_ro_compat & ~ro, "unsupported read-only-compatible filesystem features");
    reject(!ext2fs_has_feature_extents(sb) || !report.journal, "requires ext4 extents and an internal journal");
    reject(!(sb->s_state & EXT2_VALID_FS) || (sb->s_state & ~EXT2_VALID_FS), "filesystem is not clean");
    reject(report.recovery || sb->s_last_orphan != 0, "journal replay/orphan recovery required");
    reject(sb->s_journal_dev != 0 || sb->s_journal_inum == 0, "external/missing journal unsupported");
    reject(fs->blocksize != block_bytes || ::sysconf(_SC_PAGESIZE) != static_cast<long>(block_bytes),
           "initial implementation requires 4096-byte filesystem blocks and system pages");
    report.inode = resolve(fs, opts);
    report.inode_bytes = inode_bytes(fs, report.inode);
    const auto* inode = reinterpret_cast<const ext2_inode*>(report.inode_bytes.data());
    report.generation = inode->i_generation;
    report.flags = inode->i_flags;
    report.size = EXT2_I_SIZE(inode);
    report.blocks512 = ext2fs_get_stat_i_blocks(fs, const_cast<ext2_inode*>(inode));
    report.file_type = LINUX_S_ISREG(inode->i_mode) ? "regular" :
                       LINUX_S_ISDIR(inode->i_mode) ? "directory" :
                       LINUX_S_ISLNK(inode->i_mode) ? "symlink" : "other";
    reject(report.file_type != "regular", "target is not a regular file");
    reject(report.inode < sb->s_first_ino, "reserved inode unsupported");
    reject(inode->i_links_count != 1 || inode->i_dtime != 0, "target must be a live single-link inode");
    constexpr uint32_t inode_flags = EXT4_EXTENTS_FL | EXT4_HUGE_FILE_FL |
        EXT2_NODUMP_FL | EXT2_NOATIME_FL | EXT2_SYNC_FL;
    reject(inode->i_flags & ~inode_flags, "unsupported inode flags (including encryption/inline/verity/compression)");
    reject(!(inode->i_flags & EXT4_EXTENTS_FL), "target does not use extents");
    reject(!report.size || report.size % block_bytes, "target must be nonempty and block aligned");
    if (report.file_type == "regular" && inode->i_flags & EXT4_EXTENTS_FL) {
        inventory(fs, report);
        uint64_t end = 0;
        for (const auto& extent : report.extents) {
            if (extent.logical < end) throw std::runtime_error("overlapping/out-of-order logical extents");
            if (extent.logical > end) ++report.holes;
            end = extent.logical + extent.length;
            reject(!extent.unwritten, "target contains initialized extents");
            if (report.bigalloc)
                reject(extent.logical % (report.cluster_size / fs->blocksize) !=
                       extent.physical % (report.cluster_size / fs->blocksize), "invalid bigalloc cluster mapping");
        }
        if (end < report.size / fs->blocksize) ++report.holes;
        reject(report.holes != 0, "target has holes");
        reject(end != report.size / fs->blocksize, "extents do not exactly cover the file");
        auto physical = report.extents;
        std::sort(physical.begin(), physical.end(), [](const auto& a, const auto& b) { return a.physical < b.physical; });
        uint64_t previous_end = 0;
        for (const auto& extent : physical) {
            if (extent.physical < previous_end) throw std::runtime_error("shared/overlapping physical extents");
            previous_end = extent.physical + extent.length;
        }
    }
    const dgrp_t group = (report.inode - 1) / sb->s_inodes_per_group;
    const uint64_t offset = uint64_t((report.inode - 1) % sb->s_inodes_per_group) * EXT2_INODE_SIZE(sb);
    report.inode_page = {(ext2fs_inode_table_loc(fs, group) + offset / fs->blocksize) * fs->blocksize, fs->blocksize};
    report.inode_window = {report.inode_page.first + offset % fs->blocksize,
                           static_cast<uint64_t>(EXT2_INODE_SIZE(sb))};
    report.metadata.push_back(report.inode_page);
    report.metadata.push_back({1024, 1024});
    std::sort(report.metadata.begin(), report.metadata.end());
    auto physical = report.extents;
    std::sort(physical.begin(), physical.end(), [](const auto& a, const auto& b) { return a.physical < b.physical; });
    size_t index = 0;
    for (const auto& range : report.metadata) {
        while (index < physical.size() &&
               (physical[index].physical + physical[index].length) * fs->blocksize <= range.first) ++index;
        if (index < physical.size() && physical[index].physical * fs->blocksize < range.first + range.length)
            throw std::runtime_error("file data overlaps metadata");
    }
    std::sort(report.reasons.begin(), report.reasons.end());
    report.reasons.erase(std::unique(report.reasons.begin(), report.reasons.end()), report.reasons.end());
    return report;
}

void preflight(int fd, Report& report) {
    const auto start = Clock::now();
    const auto child = ::fork();
    system_check(child >= 0, "fork e2fsck");
    if (child == 0) {
        if (::dup2(fd, 9) < 0 || ::fcntl(9, F_SETFD, 0) < 0) ::_exit(126);
        ::execlp("e2fsck", "e2fsck", "-fn", "--", "/proc/self/fd/9", static_cast<char*>(nullptr));
        ::_exit(127);
    }
    int status = 0;
    while (::waitpid(child, &status, 0) < 0) {
        if (errno != EINTR) system_check(false, "wait for e2fsck");
    }
    report.preflight_seconds = std::chrono::duration<double>(Clock::now() - start).count();
    if (!WIFEXITED(status) || WEXITSTATUS(status) != 0)
        throw std::runtime_error("mandatory read-only e2fsck preflight failed");
    report.checks["read-only global integrity/ownership preflight"] = true;
}

std::string json(const Options& opts, const Report& report, bool proposed = false) {
    std::ostringstream out;
    const char* version = nullptr;
    ext2fs_get_library_version(&version, nullptr);
    out << "{\"tool_version\":\"0.1.0\",\"libext2fs_version\":" << quote(version ? version : "unknown")
        << ",\"timestamp_unix_seconds\":" << std::time(nullptr)
        << ",\"status\":" << quote(report.status) << ",\"command_line\":[";
    for (size_t i = 0; i < opts.arguments.size(); ++i) out << (i ? "," : "") << quote(opts.arguments[i]);
    out << "],\"filesystem_uuid\":" << quote(report.uuid)
        << ",\"path\":" << quote(opts.path) << ",\"inode\":" << report.inode
        << ",\"inode_generation\":" << report.generation << ",\"file_type\":" << quote(report.file_type)
        << ",\"file_size\":" << report.size << ",\"allocated_blocks_512\":" << report.blocks512
        << ",\"filesystem_block_size\":" << report.block_size << ",\"bigalloc\":" << (report.bigalloc ? "true" : "false")
        << ",\"cluster_size\":" << report.cluster_size << ",\"clean_state\":" << report.clean_state
        << ",\"has_journal\":" << (report.journal ? "true" : "false")
        << ",\"journal_replay_required\":" << (report.recovery ? "true" : "false")
        << ",\"extent_tree_depth\":" << report.depth << ",\"extent_count\":" << report.extents.size()
        << ",\"unwritten_extent_count\":" << std::count_if(report.extents.begin(), report.extents.end(), [](const auto& e) { return e.unwritten; })
        << ",\"initialized_extent_count\":" << std::count_if(report.extents.begin(), report.extents.end(), [](const auto& e) { return !e.unwritten; })
        << ",\"hole_count\":" << report.holes << ",\"eligible\":" << (report.reasons.empty() ? "true" : "false")
        << ",\"reasons\":[";
    for (size_t i = 0; i < report.reasons.size(); ++i) out << (i ? "," : "") << quote(report.reasons[i]);
    out << "],\"data_block_writes\":0,\"physical_mappings_changed\":false"
        << ",\"recipe_precheck\":{\"performed\":" << (report.recipes_checked ? "true" : "false")
        << ",\"device_block_size\":" << report.device_block_size
        << ",\"allow_dictionary\":" << (opts.dictionary ? "true" : "false")
        << ",\"allow_written_old_data\":" << (opts.written ? "true" : "false")
        << ",\"allow_zero_not_generated\":" << (opts.zero ? "true" : "false")
        << ",\"blocks_by_recipe\":{";
    bool first_recipe = true;
    for (size_t i = 0; i < report.recipes.size(); ++i) if (report.recipes[i]) {
        out << (first_recipe ? "" : ",") << quote(std::to_string(i)) << ':' << report.recipes[i];
        first_recipe = false;
    }
    out << "}}"
        << ",\"apparent_bytes_represented\":" << report.size
        << ",\"filesystem_blocks_represented\":" << (report.block_size ? report.size / report.block_size : 0)
        << ",\"safety_checks\":{";
    bool first_check = true;
    for (const auto& [name, passed] : report.checks) {
        out << (first_check ? "" : ",") << quote(name) << ':' << (passed ? "true" : "false");
        first_check = false;
    }
    out << "},\"preflight_seconds\":" << report.preflight_seconds
        << ",\"conversion_seconds\":" << report.conversion_seconds
        << ",\"metadata_io_requested_bytes\":" << report.metadata_bytes
        << ",\"metadata_io_write_calls\":" << report.metadata_calls << ",\"expected_metadata_byte_ranges\":[";
    for (size_t i = 0; i < report.metadata.size(); ++i)
        out << (i ? "," : "") << "{\"offset\":" << report.metadata[i].first << ",\"length\":" << report.metadata[i].length << "}";
    auto emit = [&](bool initialize) {
        for (size_t i = 0; i < report.extents.size(); ++i) {
            const auto& e = report.extents[i];
            out << (i ? "," : "") << "{\"logical\":" << e.logical << ",\"physical\":" << e.physical
                << ",\"length\":" << e.length << ",\"unwritten\":" << (!initialize && e.unwritten ? "true" : "false") << "}";
        }
    };
    out << "],\"inode_metadata_byte_range\":{\"offset\":" << report.inode_window.first
        << ",\"length\":" << report.inode_window.length << "},\"extents\":["; emit(false);
    if (proposed) { out << "],\"proposed_extents\":["; emit(true); }
    out << "]}\n";
    return out.str();
}

void save(int fd, const std::string& text) {
    system_check(::ftruncate(fd, 0) == 0 && ::lseek(fd, 0, SEEK_SET) == 0, "reset report");
    size_t done = 0;
    while (done < text.size()) {
        const auto count = ::write(fd, text.data() + done, text.size() - done);
        if (count < 0 && errno == EINTR) continue;
        system_check(count > 0, "write report");
        done += static_cast<size_t>(count);
    }
    system_check(::fsync(fd) == 0, "fsync report");
}

void validate_report(int fd, const struct stat& target) {
    struct stat info{};
    system_check(::fstat(fd, &info) == 0, "stat report");
    if (!S_ISREG(info.st_mode) || (S_ISBLK(target.st_mode) && info.st_dev == target.st_rdev))
        throw std::runtime_error("report must be outside the target filesystem");
}

void sync_parent(const std::string& path) {
    auto parent = std::filesystem::path(path).parent_path();
    if (parent.empty()) parent = ".";
    Fd directory(::open(parent.c_str(), O_RDONLY | O_DIRECTORY | O_CLOEXEC));
    system_check(::fsync(directory.get()) == 0, "fsync report directory");
}

void save_new(const std::string& path, const std::string& text, const struct stat& target) {
    Fd file(::open(path.c_str(), O_RDWR | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0600));
    validate_report(file.get(), target);
    save(file.get(), text);
    sync_parent(path);
}

void same_file(const Report& before, const Report& after) {
    if (before.uuid != after.uuid || before.inode != after.inode || before.size != after.size ||
        before.blocks512 != after.blocks512 || before.generation != after.generation ||
        before.flags != after.flags || before.depth != after.depth ||
        before.metadata != after.metadata || before.free_blocks != after.free_blocks ||
        before.free_inodes != after.free_inodes || before.extents.size() != after.extents.size())
        throw std::runtime_error("postcondition failed: identity/allocation/geometry changed");
    for (size_t i = 0; i < before.extents.size(); ++i) {
        auto expected = before.extents[i];
        expected.unwritten = false;
        if (expected != after.extents[i]) throw std::runtime_error("postcondition failed: extent changed");
    }
    auto old_inode = before.inode_bytes, new_inode = after.inode_bytes;
    auto mask = [](std::vector<uint32_t>& bytes) {
        auto* inode = reinterpret_cast<ext2_inode*>(bytes.data());
        std::memset(inode->i_block, 0, sizeof(inode->i_block));
        inode->osd2.linux2.l_i_checksum_lo = 0;
        if (bytes.size() * sizeof(uint32_t) >= sizeof(ext2_inode_large))
            reinterpret_cast<ext2_inode_large*>(bytes.data())->i_checksum_hi = 0;
    };
    mask(old_inode); mask(new_inode);
    if (old_inode != new_inode) throw std::runtime_error("postcondition failed: unrelated inode fields changed");
}

void summarize(const Report& report, bool verbose) {
    std::cout << report.status << ": UUID " << report.uuid << ", inode " << report.inode
              << ", " << report.size << " bytes, " << report.extents.size()
              << " on-disk extents, depth " << report.depth << '\n';
    for (const auto& reason : report.reasons)
        std::cout << (report.status == "verified" ? "No further conversion: " : "INELIGIBLE: ") << reason << '\n';
    if (verbose) for (const auto& e : report.extents)
        std::cout << "logical " << e.logical << " physical " << e.physical << " length "
                  << e.length << (e.unwritten ? " unwritten\n" : " initialized\n");
}

int run(Options opts) {
    initialize_ext2_error_table();
    struct stat identity{};
    system_check(::lstat(opts.device.c_str(), &identity) == 0, "stat device");
    if (opts.image) {
        if (!S_ISREG(identity.st_mode) || identity.st_uid != ::geteuid())
            throw std::runtime_error("--image requires an owned disposable development image");
    } else if (!S_ISBLK(identity.st_mode))
        throw std::runtime_error("--device requires a block device; --image is for development fixtures only");
    const bool mutate = opts.command == "materialize" && !opts.dry;
    // Linux O_EXCL claims the block device across mount namespaces and prevents
    // mounts while held. Image flock is advisory; attached loop images are refused.
    const int raw_fd = ::open(opts.device.c_str(), (mutate ? O_RDWR : O_RDONLY) | O_EXCL | O_NOFOLLOW | O_CLOEXEC);
    if (raw_fd < 0 && errno == EBUSY)
        throw std::runtime_error("device is mounted or otherwise busy; offline operation refused");
    Fd device(raw_fd);
    std::unique_ptr<genblock::RecipeReader> recipes;
    if (!opts.config.empty()) {
        recipes = std::make_unique<genblock::RecipeReader>(opts.config);
        if (!opts.image) bind_definition(*recipes, device.get(), identity);
    }
    if (opts.dictionary || opts.written || opts.zero)
        std::cerr << "WARNING: explicit recipe overrides enabled: dictionary=" << opts.dictionary
                  << ", WRITTEN (may expose deleted-file data)=" << opts.written
                  << ", ZERO (not generated)=" << opts.zero << '\n';
    if (S_ISBLK(identity.st_mode)) {
        int logical = 0;
        system_check(::ioctl(device.get(), BLKSSZGET, &logical) == 0, "read device logical block size");
        if (logical <= 0 || logical > static_cast<int>(block_bytes) ||
            block_bytes % static_cast<uint64_t>(logical))
            throw std::runtime_error("device logical blocks must divide 4096-byte filesystem blocks");
    }
    offline(opts.device, device.get(), identity);
    Report before;
    {
        Filesystem reader(device.get(), false);
        before = inspect(reader.fs, opts);
        if (recipes) recipe_precheck(*recipes, opts, before);
        before.checks["offline device/image identity and exclusive claim"] = true;
        if (before.reasons.empty()) preflight(device.get(), before);
        reader.audit.verify();
        reader.close();
    }
    if (opts.command == "inspect" || opts.dry || !before.reasons.empty()) {
        before.status = opts.dry ? "dry_run" : "inspected";
        if (!opts.output.empty()) save_new(opts.output, json(opts, before, opts.dry), identity);
        summarize(before, opts.verbose);
        return opts.command == "inspect" || before.reasons.empty() ? 0 : 2;
    }
    if (opts.output.empty())
        opts.output = "ext4-materialization-" + before.uuid + "-" + std::to_string(before.inode) +
                      "-" + std::to_string(::getpid()) + ".json";
    before.status = "planned";
    save_new(opts.output, json(opts, before, true), identity);
    const std::string result_path = opts.output + ".result.json";
    Fd completion(::open(result_path.c_str(), O_RDWR | O_CREAT | O_EXCL | O_NOFOLLOW | O_CLOEXEC, 0600));
    validate_report(completion.get(), identity);
    save(completion.get(), "{\"status\":\"not_completed\"}\n");
    sync_parent(result_path);
    offline(opts.device, device.get(), identity);
    Filesystem writer(device.get(), true);
    auto fresh = inspect(writer.fs, opts);
    if (recipes) {
        if (!opts.image) bind_definition(*recipes, device.get(), identity);
        recipe_precheck(*recipes, opts, fresh);
    }
    if (fresh.extents != before.extents || fresh.inode_bytes != before.inode_bytes ||
        fresh.uuid != before.uuid || !fresh.reasons.empty())
        throw std::runtime_error("filesystem changed since validation");
    writer.audit.allowed = before.metadata;
    writer.audit.inode_page = before.inode_page;
    writer.audit.inode_window = before.inode_window;
    writer.audit.original_inode_page.resize(static_cast<size_t>(before.inode_page.length));
    check(io_channel_read_blk64(writer.fs->io, before.inode_page.first / block_bytes, 1,
                               writer.audit.original_inode_page.data()), "snapshot neighboring inodes");
    writer.audit.enabled = true;
    const auto start = Clock::now();
    // A crash cannot be atomic. Persist the unclean state before changing any
    // extent, and restore it only after all mapping/checksum postconditions pass.
    writer.fs->flags |= EXT2_FLAG_SUPER_ONLY | EXT2_FLAG_MASTER_SB_ONLY;
    writer.fs->super->s_state &= static_cast<uint16_t>(~EXT2_VALID_FS);
    ext2fs_mark_super_dirty(writer.fs);
    check(ext2fs_flush(writer.fs), "persist unclean state");
    writer.audit.verify();
    {
        Extents tree(writer.fs, before.inode);
        for (const auto& e : before.extents) {
            check(ext2fs_extent_goto(tree.handle, e.logical), "locate original extent");
            ext2fs_extent current{};
            check(ext2fs_extent_get(tree.handle, EXT2_EXTENT_CURRENT, &current), "reread original extent");
            if (current.e_lblk != e.logical || current.e_pblk != e.physical ||
                current.e_len != e.length || !(current.e_flags & EXT2_EXTENT_FLAGS_UNINIT))
                throw std::runtime_error("extent changed during conversion");
            current.e_flags &= ~EXT2_EXTENT_FLAGS_UNINIT;
            check(ext2fs_extent_replace(tree.handle, 0, &current), "replace extent state");
            // e2fsprogs 1.47.0's replace ignores update_path's error return.
            // The I/O latch independently detects every rejected/failed write.
            writer.audit.verify();
        }
    }
    ext2fs_mark_changed(writer.fs);
    check(io_channel_flush(writer.fs->io), "flush extent metadata");
    {
        Filesystem reader(device.get(), false);
        same_file(before, inspect(reader.fs, opts));
        reader.close();
    }
    writer.fs->super->s_state = before.clean_state;
    ext2fs_mark_super_dirty(writer.fs);
    check(ext2fs_flush(writer.fs), "restore clean state");
    writer.close();
    system_check(::fsync(device.get()) == 0, "fsync target");
    Report after;
    {
        Filesystem reader(device.get(), false);
        after = inspect(reader.fs, opts);
        same_file(before, after);
        if (after.clean_state != before.clean_state || after.recovery)
            throw std::runtime_error("postcondition failed: filesystem/journal state");
        reader.close();
    }
    after.status = "verified";
    after.recipes_checked = before.recipes_checked;
    after.device_block_size = before.device_block_size;
    after.recipes = before.recipes;
    after.preflight_seconds = before.preflight_seconds;
    after.conversion_seconds = std::chrono::duration<double>(Clock::now() - start).count();
    after.metadata_bytes = writer.audit.requested_bytes;
    after.metadata_calls = writer.audit.write_calls;
    save(completion.get(), json(opts, after));
    summarize(after, opts.verbose);
    std::cout << "Manifest: " << opts.output << "\nMetadata I/O requested: " << after.metadata_bytes
              << " bytes; target data-block writes: 0\n";
    return 0;
}

} // namespace

int main(int argc, char** argv) {
    if (argc == 2 && std::string(argv[1]) == "--help") {
        std::cout << "procedural-ext4-materialize inspect|materialize --device DEVICE --path /INTERNAL/PATH\n"
                     "  --genblock-config CONFIG (required for devices; GENERATED-only by default)\n"
                     "  [--inode N] [--dry-run] [--verbose] [--json-output NEW_FILE]\n"
                     "  [--allow-dictionary]\n"
                     "  [--allow-written-i-know-this-may-expose-old-data]\n"
                     "  [--allow-zero-i-know-this-is-not-generated]\n"
                     "  --image FILE is only for owned, unattached development fixtures, never backing/map files\n"
                     "  materialize requires --confirm-offline-metadata-change unless --dry-run\n"
                     "Experimental, offline only. Disposable ext4 filesystems; no rollback.\n";
        return 0;
    }
    Options opts;
    try {
        opts = options(argc, argv);
        return run(opts);
    }
    catch (const std::exception& error) {
        std::cerr << "procedural-ext4-materialize: " << error.what() << '\n';
        try {
            if (!opts.output.empty() && !std::filesystem::exists(opts.output)) {
                Report report;
                report.status = "refused";
                report.reasons.emplace_back(error.what());
                struct stat target{};
                ::lstat(opts.device.c_str(), &target);
                save_new(opts.output, json(opts, report), target);
            }
        } catch (const std::exception& report_error) {
            std::cerr << "Cannot save refusal report: " << report_error.what() << '\n';
        }
        return 1;
    }
}
