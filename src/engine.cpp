#include "genblock/engine.hpp"

#include <algorithm>
#include <array>
#include <bit>
#include <charconv>
#include <fcntl.h>
#include <iomanip>
#include <iostream>
#include <limits>
#include <sstream>
#include <stdexcept>
#include <sys/file.h>
#include <sys/stat.h>
#include <sys/statvfs.h>

namespace genblock {
namespace {

constexpr uint64_t max_offset = static_cast<uint64_t>(std::numeric_limits<off_t>::max());
constexpr unsigned max_dictionaries = 256 - static_cast<unsigned>(BlockState::DictionaryBase);

Fd open_file(const std::filesystem::path& path, int flags) {
    Fd fd(::open(path.c_str(), flags | O_CLOEXEC | O_NOFOLLOW, 0600));
    if (fd.get() < 0) fail_errno("open " + path.string());
    return fd;
}

struct stat file_stat(int fd) {
    struct stat st {};
    if (::fstat(fd, &st) < 0) fail_errno("fstat");
    if (!S_ISREG(st.st_mode)) throw std::runtime_error("expected a regular file");
    return st;
}

void lock_file(int fd) {
    if (::flock(fd, LOCK_EX | LOCK_NB) < 0) fail_errno("device file is already locked");
}

bool same_file(int a, int b) {
    const auto sa = file_stat(a);
    const auto sb = file_stat(b);
    return sa.st_dev == sb.st_dev && sa.st_ino == sb.st_ino;
}

void read_exact(int fd, std::span<uint8_t> bytes, uint64_t offset) {
    size_t done = 0;
    while (done < bytes.size()) {
        const auto n = ::pread(fd, bytes.data() + done, bytes.size() - done,
                               static_cast<off_t>(offset + done));
        if (n < 0) {
            if (errno == EINTR) continue;
            fail_errno("pread");
        }
        // A map/backing/dictionary truncation is corruption, not GENERATED.
        if (n == 0) throw std::runtime_error("unexpected end of file");
        done += static_cast<size_t>(n);
    }
}

void write_exact(int fd, std::span<const uint8_t> bytes, uint64_t offset) {
    size_t done = 0;
    while (done < bytes.size()) {
        const auto n = ::pwrite(fd, bytes.data() + done, bytes.size() - done,
                                static_cast<off_t>(offset + done));
        if (n < 0) {
            if (errno == EINTR) continue;
            fail_errno("pwrite");
        }
        if (n == 0) throw std::runtime_error("pwrite made no progress");
        done += static_cast<size_t>(n);
    }
}

void write_text(int fd, const std::string& text, uint64_t offset) {
    write_exact(fd, {reinterpret_cast<const uint8_t*>(text.data()), text.size()}, offset);
}

void sync_file(int fd) {
    int result;
    do { result = ::fdatasync(fd); } while (result < 0 && errno == EINTR);
    if (result < 0) fail_errno("fdatasync");
}

void sync_parent(const std::filesystem::path& path) {
    Fd fd(::open(path.parent_path().c_str(), O_RDONLY | O_DIRECTORY | O_CLOEXEC));
    if (fd.get() < 0 || ::fsync(fd.get()) < 0) fail_errno("fsync parent directory");
}

std::filesystem::path absolute_path(const std::filesystem::path& path) {
    return std::filesystem::absolute(path).lexically_normal();
}

std::filesystem::path config_file(const std::filesystem::path& path) {
    auto file = absolute_path(path);
    if (std::filesystem::is_directory(file)) file /= "volume.conf";
    return std::filesystem::canonical(file.parent_path()) / file.filename();
}

std::filesystem::path confined_path(const std::filesystem::path& root,
                                    const std::filesystem::path& path) {
    const auto resolved = std::filesystem::weakly_canonical(path.is_absolute() ? path : root / path);
    const auto relative = resolved.lexically_relative(root);
    if (relative.empty() || relative == "." || *relative.begin() == "..")
        throw std::invalid_argument("path resolves outside the volume directory");
    return resolved;
}

void validate_geometry(uint32_t block_size, uint64_t block_count) {
    if (block_size < 512 || block_size > 4096 || !std::has_single_bit(block_size))
        throw std::invalid_argument("block size must be a power of two from 512 through 4096");
    if (block_count == 0 || block_count > max_offset / block_size)
        throw std::invalid_argument("capacity is empty or exceeds signed 64-bit file offsets");
}

Config read_config(int fd, const std::filesystem::path& path) {
    const auto size = file_stat(fd).st_size;
    if (size <= 0 || size > 1024 * 1024) throw std::runtime_error("invalid config size");
    std::vector<uint8_t> bytes(static_cast<size_t>(size));
    read_exact(fd, bytes, 0);
    std::istringstream input(std::string(bytes.begin(), bytes.end()));
    Config config;
    std::string key, value;
    uint64_t block_size = 0;
    if (!(input >> key >> config.format_version) || key != "genblock" ||
        (config.format_version != 1 && config.format_version != 2) ||
        !(input >> key >> value) || key != "generator" || value != "splitmix64-v1")
        throw std::runtime_error("invalid config header");
    if (config.format_version == 2) {
        if (!(input >> key >> config.volume_id) || key != "volume_id" ||
            !valid_volume_id(config.volume_id))
            throw std::runtime_error("missing or invalid volume UUID");
        config.volume_directory = path.parent_path();
    }
    if (!(input >> key >> block_size) || key != "block_size" || block_size > 4096 ||
        !(input >> key >> config.block_count) || key != "block_count" ||
        !(input >> key >> config.seed) || key != "seed")
        throw std::runtime_error("invalid config header");
    config.block_size = static_cast<uint32_t>(block_size);
    validate_geometry(config.block_size, config.block_count);
    if (!(input >> key >> std::quoted(value)) || key != "data")
        throw std::runtime_error("missing data path");
    config.data_path = value;
    if (!(input >> key >> std::quoted(value)) || key != "map")
        throw std::runtime_error("missing map path");
    config.map_path = value;
    while (input >> key) {
        uint64_t blocks = 0;
        if (key != "dictionary" || !(input >> blocks >> std::quoted(value)) ||
            blocks == 0 || blocks > max_offset / config.block_size)
            throw std::runtime_error("invalid dictionary record");
        config.dictionaries.push_back({value, blocks});
    }
    if (config.dictionaries.size() > max_dictionaries)
        throw std::runtime_error("invalid dictionary count");
    if (config.format_version == 1) {
        if (!config.data_path.is_absolute() || !config.map_path.is_absolute())
            throw std::runtime_error("legacy data and map paths must be absolute");
        for (const auto& source : config.dictionaries)
            if (!source.path.is_absolute()) throw std::runtime_error("dictionary paths must be absolute");
    } else {
        if (config.data_path != "data" || config.map_path != "map")
            throw std::runtime_error("directory volumes require relative data and map names");
        confined_path(config.volume_directory, config.data_path);
        confined_path(config.volume_directory, config.map_path);
        config.data_path = config.volume_directory / config.data_path;
        config.map_path = config.volume_directory / config.map_path;
        for (auto& source : config.dictionaries) {
            if (source.path.is_absolute())
                throw std::runtime_error("directory dictionary paths must be relative");
            source.path = confined_path(config.volume_directory, source.path);
        }
    }
    return config;
}

// SplitMix64's documented output mixer. Unsigned overflow is intentional.
uint64_t mix64(uint64_t value) {
    value = (value ^ (value >> 30)) * UINT64_C(0xbf58476d1ce4e5b9);
    value = (value ^ (value >> 27)) * UINT64_C(0x94d049bb133111eb);
    return value ^ (value >> 31);
}

} // namespace

Config load_config(const std::filesystem::path& config_path) {
    const auto file = config_file(config_path);
    auto fd = open_file(file, O_RDONLY);
    return read_config(fd.get(), file);
}

uint64_t parse_number(const std::string& text) {
    uint64_t result = 0;
    const auto [end, error] = std::from_chars(text.data(), text.data() + text.size(), result);
    if (error != std::errc{} || end != text.data() + text.size())
        throw std::invalid_argument("expected an unsigned decimal integer: " + text);
    return result;
}

RecipeReader::RecipeReader(const std::filesystem::path& config_path)
    : config_fd_(open_file(config_file(config_path), O_RDONLY)) {
    config_ = read_config(config_fd_.get(), config_file(config_path));
    data_fd_ = open_file(config_.data_path, O_RDONLY);
    map_fd_ = open_file(config_.map_path, O_RDONLY);
    if (same_file(config_fd_.get(), data_fd_.get()) ||
        same_file(config_fd_.get(), map_fd_.get()) || same_file(data_fd_.get(), map_fd_.get()))
        throw std::runtime_error("config, data, and map refer to the same inode");
    if (static_cast<uint64_t>(file_stat(data_fd_.get()).st_size) != config_.capacity() ||
        static_cast<uint64_t>(file_stat(map_fd_.get()).st_size) != config_.block_count)
        throw std::runtime_error("backing or map size does not match config");
}

void RecipeReader::read_states(uint64_t first, std::span<uint8_t> output) const {
    if (first > config_.block_count || output.size() > config_.block_count - first)
        throw std::out_of_range("recipe range exceeds device");
    read_exact(map_fd_.get(), output, first);
}

bool RecipeReader::held_by(int pid) const {
    if (pid <= 0) return false;
    const std::array expected {file_stat(config_fd_.get()), file_stat(data_fd_.get()),
                               file_stat(map_fd_.get())};
    std::array<bool, 3> found {};
    for (const auto& entry : std::filesystem::directory_iterator("/proc/" + std::to_string(pid) + "/fd")) {
        struct stat info {};
        if (::stat(entry.path().c_str(), &info) < 0) {
            if (errno == ENOENT) continue;
            fail_errno("identify backend file descriptors");
        }
        for (size_t i = 0; i < expected.size(); ++i)
            if (info.st_dev == expected[i].st_dev && info.st_ino == expected[i].st_ino) found[i] = true;
    }
    return std::all_of(found.begin(), found.end(), [](bool value) { return value; });
}

void Engine::create(const std::filesystem::path& config_path, uint64_t capacity,
                    uint32_t block_size, uint64_t seed,
                    const std::filesystem::path& data_path,
                    const std::filesystem::path& map_path,
                    const std::string& volume_id,
                    const VolumeCheckpoint& checkpoint) {
    if (block_size == 0) throw std::invalid_argument("block size is zero");
    validate_geometry(block_size, capacity / block_size);
    const auto conf = absolute_path(config_path);
    const auto data = absolute_path(data_path);
    const auto map = absolute_path(map_path);
    if (conf == data || conf == map || data == map)
        throw std::invalid_argument("config, data, and map must have distinct paths");
    if (!volume_id.empty() &&
        (!valid_volume_id(volume_id) || conf.filename() != "volume.conf" ||
         data != conf.parent_path() / "data" || map != conf.parent_path() / "map"))
        throw std::invalid_argument("invalid directory volume definition");
    const auto step = [&](std::string_view name) { if (checkpoint) checkpoint(name); };
    Config config {block_size, capacity / block_size, seed, data, map, {}};
    bool made_conf = false, made_data = false, made_map = false;
    try {
        // Reserve and lock the config first so concurrent creators cannot win
        // the same definition. O_EXCL never truncates an operator's file.
        auto cf = open_file(conf, O_RDWR | O_CREAT | O_EXCL);
        made_conf = true;
        lock_file(cf.get());
        step("create.config-open");
        auto df = open_file(data, O_RDWR | O_CREAT | O_EXCL);
        made_data = true;
        step("create.data-open");
        auto mf = open_file(map, O_RDWR | O_CREAT | O_EXCL);
        made_map = true;
        step("create.map-open");
        if (::ftruncate(df.get(), static_cast<off_t>(config.capacity())) < 0)
            fail_errno("ftruncate sparse data (check host filesystem size limits)");
        step("create.data-size");
        if (::ftruncate(mf.get(), static_cast<off_t>(config.block_count)) < 0)
            fail_errno("ftruncate sparse files (check host filesystem size limits)");
        step("create.map-size");
        sync_file(df.get());
        step("create.data-sync");
        sync_file(mf.get());
        step("create.map-sync");
        std::ostringstream text;
        text << "genblock " << (volume_id.empty() ? 1 : 2) << "\ngenerator splitmix64-v1\n";
        if (!volume_id.empty()) text << "volume_id " << volume_id << '\n';
        text << "block_size " << block_size
             << "\nblock_count " << config.block_count << "\nseed " << seed
             << "\ndata " << std::quoted(volume_id.empty() ? data.string() : std::string("data"))
             << "\nmap " << std::quoted(volume_id.empty() ? map.string() : std::string("map")) << '\n';
        write_text(cf.get(), text.str(), 0);
        step("create.config-write");
        sync_file(cf.get());
        step("create.config-sync");
        if (volume_id.empty()) {
            sync_parent(data);
            sync_parent(map);
            sync_parent(conf);
        }
    } catch (...) {
        // Only names exclusively created by this invocation are ours to remove.
        if (made_map) ::unlink(map.c_str());
        if (made_data) ::unlink(data.c_str());
        if (made_conf) ::unlink(conf.c_str());
        throw;
    }
}

Engine::Engine(const std::filesystem::path& config_path) {
    const auto file = config_file(config_path);
    config_fd_ = open_file(file, O_RDWR);
    lock_file(config_fd_.get());
    config_ = read_config(config_fd_.get(), file);
    if (config_.format_version == 2) {
        Fd directory(::open(file.parent_path().c_str(), O_RDONLY | O_DIRECTORY | O_CLOEXEC | O_NOFOLLOW));
        if (directory.get() < 0 || ::flock(directory.get(), LOCK_SH | LOCK_NB) < 0)
            fail_errno("volume directory is busy");
        struct stat held {}, current {};
        if (::fstat(directory.get(), &held) < 0 || ::stat(file.parent_path().c_str(), &current) < 0 ||
            held.st_dev != current.st_dev || held.st_ino != current.st_ino)
            throw std::runtime_error("config directory changed while opening");
        Fd current_config(::openat(directory.get(), file.filename().c_str(), O_RDONLY | O_CLOEXEC | O_NOFOLLOW));
        if (current_config.get() < 0) fail_errno("open volume config");
        if (!same_file(config_fd_.get(), current_config.get()))
            throw std::runtime_error("config changed while locking volume directory");
        volume_fd_ = std::move(directory);
    }
    data_fd_ = open_file(config_.data_path, O_RDWR);
    map_fd_ = open_file(config_.map_path, O_RDWR);
    if (same_file(config_fd_.get(), data_fd_.get()) ||
        same_file(config_fd_.get(), map_fd_.get()) || same_file(data_fd_.get(), map_fd_.get()))
        throw std::runtime_error("config, data, and map refer to the same inode");
    lock_file(data_fd_.get());
    lock_file(map_fd_.get());
    if (static_cast<uint64_t>(file_stat(data_fd_.get()).st_size) != config_.capacity() ||
        static_cast<uint64_t>(file_stat(map_fd_.get()).st_size) != config_.block_count)
        throw std::runtime_error("backing or map size does not match config");
    struct statvfs fs {};
    if (::fstatvfs(map_fd_.get(), &fs) < 0) fail_errno("fstatvfs map");
    if (fs.f_frsize != 0) map_allocation_unit_ = fs.f_frsize;
    dictionaries_.reserve(max_dictionaries);
    config_.dictionaries.reserve(max_dictionaries);
    for (const auto& source : config_.dictionaries) {
        auto dictionary = open_dictionary(source.path);
        if (dictionary.block_count < source.block_count)
            throw std::runtime_error("dictionary is shorter than its registered block count");
        // Ignore subsequent growth: modulo addressing is part of the saved
        // definition, not something that should change when a file is reopened.
        dictionary.block_count = source.block_count;
        dictionaries_.push_back(std::move(dictionary));
    }
}

void Engine::check_range(uint64_t first, uint64_t count) const {
    if (first > config_.block_count || count > config_.block_count - first)
        throw std::out_of_range("logical block range exceeds device");
}

uint8_t Engine::block_state(uint64_t block) const {
    check_range(block, 1);
    uint8_t state = 0;
    read_exact(map_fd_.get(), {&state, 1}, block);
    return state;
}

void Engine::generate_block(uint64_t block, std::span<uint8_t> output) const {
    uint64_t stream = config_.seed ^ mix64(block);
    for (size_t i = 0; i < output.size(); i += 8) {
        stream += UINT64_C(0x9e3779b97f4a7c15);
        const uint64_t word = mix64(stream);
        // Explicit little endian serialization keeps generation stable across
        // host architectures; no advancing stream is shared between blocks.
        for (unsigned j = 0; j < 8; ++j)
            output[i + j] = static_cast<uint8_t>(word >> (j * 8));
    }
}

void Engine::read_backing_block(uint64_t block, std::span<uint8_t> output) const {
    read_exact(data_fd_.get(), output, block * config_.block_size);
}

Engine::Dictionary Engine::open_dictionary(const std::filesystem::path& path) const {
    auto fd = open_file(path, O_RDONLY);
    if (same_file(fd.get(), config_fd_.get()) || same_file(fd.get(), data_fd_.get()) ||
        same_file(fd.get(), map_fd_.get()))
        throw std::invalid_argument("dictionary cannot alias a mutable device file");
    const auto count = static_cast<uint64_t>(file_stat(fd.get()).st_size) / config_.block_size;
    if (count == 0) throw std::invalid_argument("dictionary needs at least one complete block");
    return {std::move(fd), count};
}

void Engine::read_dictionary_block(uint64_t block, unsigned index,
                                   std::span<uint8_t> output) const {
    if (index >= dictionaries_.size())
        throw std::runtime_error("map references an unregistered dictionary");
    const auto& dictionary = dictionaries_[index];
    read_exact(dictionary.fd.get(), output,
               (block % dictionary.block_count) * config_.block_size);
}

void Engine::read_block(uint64_t block, std::span<uint8_t> output) const {
    if (output.size() != config_.block_size) throw std::invalid_argument("read needs one block");
    const auto state = block_state(block);
    // Allocation is never consulted: stale data and holes cannot override map.
    switch (static_cast<BlockState>(state)) {
    case BlockState::Generated:
        generate_block(block, output);
        break;
    case BlockState::Written:
        read_backing_block(block, output);
        break;
    case BlockState::Zero:
        std::fill(output.begin(), output.end(), 0);
        break;
    default:
        if (state < static_cast<uint8_t>(BlockState::DictionaryBase))
            throw std::runtime_error("unsupported reserved map state " + std::to_string(state));
        read_dictionary_block(block, state - static_cast<uint8_t>(BlockState::DictionaryBase), output);
        break;
    }
}

void Engine::set_block_state(uint64_t block, uint8_t state) {
    write_exact(map_fd_.get(), {&state, 1}, block);
}

void Engine::write_block(uint64_t block, std::span<const uint8_t> input) {
    check_range(block, 1);
    if (input.size() != config_.block_size) throw std::invalid_argument("write needs one block");
    // Never publish WRITTEN before a complete backing write succeeds. This is
    // runtime ordering, not a journal: see design.md for power-loss limitations.
    write_exact(data_fd_.get(), input, block * config_.block_size);
    set_block_state(block, static_cast<uint8_t>(BlockState::Written));
}

void Engine::punch_hole(int fd, uint64_t offset, uint64_t length) {
    if (length == 0) return;
    if (::fallocate(fd, FALLOC_FL_PUNCH_HOLE | FALLOC_FL_KEEP_SIZE,
                    static_cast<off_t>(offset), static_cast<off_t>(length)) < 0 && !warned_punch_) {
        const int error = errno;
        warned_punch_ = true;
        // Reclamation is best effort; the committed map already defines the
        // new contents. Unsupported sparse operations must not change semantics.
        std::cerr << "warning: hole punching failed (" << std::generic_category().message(error)
                  << "); logical state updated, physical storage may remain\n";
    }
}

void Engine::punch_backing_hole(uint64_t first, uint64_t count) {
    punch_hole(data_fd_.get(), first * config_.block_size, count * config_.block_size);
}

void Engine::change_range(uint64_t first, uint64_t count, uint8_t state) {
    check_range(first, count);
    std::array<uint8_t, 64 * 1024> states {};
    states.fill(state);
    while (count != 0) {
        const auto chunk = std::min<uint64_t>(count, states.size());
        // Publish first: a failed map write must not leave WRITTEN pointing at
        // punched-out data. Range failures can leave a partially changed range.
        write_exact(map_fd_.get(), {states.data(), static_cast<size_t>(chunk)}, first);
        punch_backing_hole(first, chunk);
        if (state == static_cast<uint8_t>(BlockState::Generated)) {
            const auto unit = map_allocation_unit_;
            const auto start = first + (unit - first % unit) % unit;
            const auto end = (first + chunk) / unit * unit;
            if (end > start) punch_hole(map_fd_.get(), start, end - start);
        }
        first += chunk;
        count -= chunk;
    }
}

void Engine::discard_blocks(uint64_t first, uint64_t count) {
    change_range(first, count, static_cast<uint8_t>(BlockState::Generated));
}

void Engine::zero_blocks(uint64_t first, uint64_t count) {
    change_range(first, count, static_cast<uint8_t>(BlockState::Zero));
}

void Engine::assign_dictionary(uint64_t first, uint64_t count, unsigned index) {
    if (index >= dictionaries_.size()) throw std::invalid_argument("unknown dictionary index");
    change_range(first, count, static_cast<uint8_t>(index + static_cast<unsigned>(BlockState::DictionaryBase)));
}

unsigned Engine::add_dictionary(const std::filesystem::path& path) {
    if (dictionaries_.size() >= max_dictionaries)
        throw std::invalid_argument("all 248 dictionary indices are in use");
    const auto absolute = config_.format_version == 2
        ? confined_path(config_.volume_directory, absolute_path(path)) : absolute_path(path);
    auto dictionary = open_dictionary(absolute);
    const auto saved = config_.format_version == 2
        ? absolute.lexically_relative(config_.volume_directory) : absolute;
    std::ostringstream record;
    record << "dictionary " << dictionary.block_count << ' ' << std::quoted(saved.string()) << '\n';
    const auto old_size = file_stat(config_fd_.get()).st_size;
    try {
        write_text(config_fd_.get(), record.str(), static_cast<uint64_t>(old_size));
        sync_file(config_fd_.get());
    } catch (...) {
        // Preserve the old parseable definition after a partial append if the
        // filesystem still accepts rollback. A power-loss append can be torn.
        if (::ftruncate(config_fd_.get(), old_size) < 0)
            std::cerr << "warning: could not roll back dictionary append; config may be incomplete\n";
        throw;
    }
    const auto index = static_cast<unsigned>(dictionaries_.size());
    const auto blocks = dictionary.block_count;
    dictionaries_.push_back(std::move(dictionary));
    config_.dictionaries.push_back({absolute, blocks});
    return index;
}

void Engine::flush() {
    // With one serialized engine, this persists all earlier data before map.
    sync_file(data_fd_.get());
    sync_file(map_fd_.get());
}

} // namespace genblock
