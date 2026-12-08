#include "genblock/engine.hpp"

#include <algorithm>
#include <array>
#include <cstdio>
#include <fcntl.h>
#include <fstream>
#include <optional>
#include <set>
#include <stdexcept>
#include <sys/file.h>
#include <sys/random.h>
#include <sys/stat.h>

namespace genblock {
namespace {

namespace fs = std::filesystem;

struct Pending {
    std::string name;
    std::string id;
    bool creating;
};

bool valid_name(std::string_view name) {
    return !name.empty() && name != "." && name != ".." &&
        name.find(".tmp-") == name.npos && name.find(".deleting-") == name.npos;
}

std::optional<Pending> pending_name(const std::string& name) {
    for (const std::string marker : {".tmp-", ".deleting-"}) {
        const auto position = name.rfind(marker);
        if (position == name.npos) continue;
        const auto base = name.substr(0, position);
        const auto id = name.substr(position + marker.size());
        if (valid_name(base) && valid_volume_id(id))
            return Pending {base, id, marker == ".tmp-"};
    }
    return {};
}

fs::path volume_path(const fs::path& path) {
    auto absolute = fs::absolute(path).lexically_normal();
    if (absolute.filename().empty()) absolute = absolute.parent_path();
    if (!valid_name(absolute.filename().string()))
        throw std::invalid_argument("invalid or reserved volume directory name");
    return fs::canonical(absolute.parent_path()) / absolute.filename();
}

Fd open_directory(const fs::path& path) {
    Fd fd(::open(path.c_str(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC));
    if (fd.get() < 0) fail_errno("open volume directory " + path.string());
    return fd;
}

void lock(int fd, int operation) {
    if (::flock(fd, operation) < 0) fail_errno("volume is in progress or busy");
}

void sync_directory(int fd) {
    int result;
    do { result = ::fsync(fd); } while (result < 0 && errno == EINTR);
    if (result < 0) fail_errno("fsync volume directory");
}

void step(const VolumeCheckpoint& checkpoint, std::string_view name) {
    if (checkpoint) checkpoint(name);
}

std::string random_id() {
    std::array<unsigned char, 16> bytes {};
    size_t done = 0;
    while (done != bytes.size()) {
        const auto count = ::getrandom(bytes.data() + done, bytes.size() - done, 0);
        if (count < 0) {
            if (errno == EINTR) continue;
            fail_errno("generate volume UUID");
        }
        if (count == 0) throw std::runtime_error("getrandom made no progress");
        done += static_cast<size_t>(count);
    }
    bytes[6] = static_cast<unsigned char>((bytes[6] & 15U) | 64U);
    bytes[8] = static_cast<unsigned char>((bytes[8] & 63U) | 128U);
    constexpr char hex[] = "0123456789abcdef";
    std::string result;
    for (size_t i = 0; i < bytes.size(); ++i) {
        if (i == 4 || i == 6 || i == 8 || i == 10) result += '-';
        result += hex[bytes[i] >> 4];
        result += hex[bytes[i] & 15];
    }
    return result;
}

void rename_new(const fs::path& from, const fs::path& to) {
    if (::renameat2(AT_FDCWD, from.c_str(), AT_FDCWD, to.c_str(), RENAME_NOREPLACE) < 0)
        fail_errno("rename volume without replacement (destination must not exist)");
}

struct Layout {
    std::vector<fs::path> files;
    std::vector<fs::path> directories;
};

bool partial_initial_config(const fs::path& path, const std::string& id) {
    if (fs::file_size(path) > 1024) return false;
    std::ifstream input(path, std::ios::binary);
    const std::string text((std::istreambuf_iterator<char>(input)), {});
    size_t position = 0;
    bool incomplete = false;
    const auto literal = [&](std::string_view expected) {
        const auto count = std::min(expected.size(), text.size() - position);
        if (text.compare(position, count, expected.substr(0, count)) != 0) return false;
        position += count;
        if (count < expected.size()) incomplete = true;
        return true;
    };
    if (!literal("genblock 2\ngenerator splitmix64-v1\nvolume_id " + id + "\n")) return false;
    if (incomplete) return true;
    for (const std::string_view field : {"block_size ", "block_count ", "seed "}) {
        if (!literal(field)) return false;
        if (incomplete) return true;
        const auto begin = position;
        while (position < text.size() && text[position] >= '0' && text[position] <= '9') ++position;
        if (position == text.size()) return true;
        if (begin == position || !literal("\n")) return false;
    }
    return literal("data \"data\"\nmap \"map\"\n") && incomplete;
}

Layout inspect_layout(const fs::path& directory, const Pending& pending) {
    Layout layout;
    std::set<fs::path> allowed {"volume.conf", "data", "map"};
    std::set<fs::path> allowed_directories;
    for (const auto& entry : fs::recursive_directory_iterator(directory)) {
        const auto status = entry.symlink_status();
        if (fs::is_regular_file(status)) layout.files.push_back(entry.path());
        else if (fs::is_directory(status)) layout.directories.push_back(entry.path());
        else throw std::runtime_error("unrecognized entry (symlinks and special files are not removed)");
    }
    const auto config_path = directory / "volume.conf";
    const bool has_config = std::find(layout.files.begin(), layout.files.end(), config_path) != layout.files.end();
    std::optional<Config> config;
    if (has_config) {
        try { config = load_config(config_path); }
        catch (const std::exception&) {
            // Staging may contain an empty or partially written initial config.
            if (!pending.creating || !partial_initial_config(config_path, pending.id)) throw;
        }
    } else if (!layout.files.empty() || !layout.directories.empty()) {
        throw std::runtime_error("unrecognized contents without a volume config");
    }
    if (config) {
        if (config->format_version != 2 || config->volume_id != pending.id)
            throw std::runtime_error("volume identity does not match lifecycle directory");
        if (pending.creating && !config->dictionaries.empty())
            throw std::runtime_error("unexpected dictionaries in a staging volume");
        for (const auto& dictionary : config->dictionaries) {
            const auto relative = dictionary.path.lexically_relative(directory);
            allowed.insert(relative);
            auto parent = relative.parent_path();
            while (!parent.empty()) {
                allowed_directories.insert(parent);
                parent = parent.parent_path();
            }
        }
    }
    for (const auto& file : layout.files)
        if (!allowed.contains(file.lexically_relative(directory)))
            throw std::runtime_error("unrecognized file: " + file.filename().string());
    for (const auto& child : layout.directories)
        if (!allowed_directories.contains(child.lexically_relative(directory)))
            throw std::runtime_error("unrecognized subdirectory: " + child.filename().string());
    return layout;
}

std::vector<Fd> lock_files(const Layout& layout) {
    std::vector<Fd> result;
    for (const auto& path : layout.files) {
        Fd fd(::open(path.c_str(), O_RDONLY | O_NOFOLLOW | O_CLOEXEC));
        if (fd.get() < 0) fail_errno("open lifecycle file");
        lock(fd.get(), LOCK_EX | LOCK_NB);
        result.push_back(std::move(fd));
    }
    return result;
}

void remove_layout(const fs::path& directory, int directory_fd, int parent_fd,
                   Layout layout, const VolumeCheckpoint& checkpoint) {
    const auto config = directory / "volume.conf";
    for (const auto& file : layout.files) {
        if (file == config) continue;
        if (!fs::remove(file)) throw std::runtime_error("lifecycle file disappeared");
        step(checkpoint, "delete.unlink." + file.lexically_relative(directory).generic_string());
    }
    std::sort(layout.directories.begin(), layout.directories.end(),
              [](const auto& a, const auto& b) { return a.native().size() > b.native().size(); });
    for (const auto& child : layout.directories) {
        auto fd = open_directory(child);
        sync_directory(fd.get());
        if (!fs::remove(child)) throw std::runtime_error("lifecycle subdirectory disappeared");
        step(checkpoint, "delete.subdirectory");
    }
    // Keep the dictionary manifest until all other removals are durable.
    sync_directory(directory_fd);
    step(checkpoint, "delete.contents-sync");
    if (std::find(layout.files.begin(), layout.files.end(), config) != layout.files.end()) {
        if (!fs::remove(config)) throw std::runtime_error("volume config disappeared");
        step(checkpoint, "delete.config");
    }
    sync_directory(directory_fd);
    step(checkpoint, "delete.directory-sync");
    if (::rmdir(directory.c_str()) < 0) fail_errno("remove lifecycle directory");
    step(checkpoint, "delete.rmdir");
    sync_directory(parent_fd);
    step(checkpoint, "delete.final-parent-sync");
}

} // namespace

bool valid_volume_id(std::string_view id) {
    if (id.size() != 36) return false;
    for (size_t i = 0; i < id.size(); ++i) {
        if (i == 8 || i == 13 || i == 18 || i == 23) {
            if (id[i] != '-') return false;
        } else if (!((id[i] >= '0' && id[i] <= '9') ||
                     (id[i] >= 'a' && id[i] <= 'f') || (id[i] >= 'A' && id[i] <= 'F'))) {
            return false;
        }
    }
    return true;
}

void create_volume(const fs::path& directory, uint64_t capacity, uint32_t block_size,
                   uint64_t seed, const std::string& id, const VolumeCheckpoint& checkpoint) {
    if (!id.empty() && !valid_volume_id(id)) throw std::invalid_argument("invalid volume UUID");
    const auto final = volume_path(directory);
    const auto volume_id = id.empty() ? random_id() : id;
    auto parent = open_directory(final.parent_path());
    lock(parent.get(), LOCK_EX);
    struct stat existing {};
    if (::lstat(final.c_str(), &existing) == 0)
        throw std::runtime_error("volume destination already exists");
    if (errno != ENOENT) fail_errno("inspect volume destination");
    const fs::path staging = final.string() + ".tmp-" + volume_id;
    if (::mkdir(staging.c_str(), 0700) < 0) fail_errno("create staging directory (sweep interrupted operations first)");
    auto held = open_directory(staging);
    lock(held.get(), LOCK_EX | LOCK_NB);
    lock(parent.get(), LOCK_UN);
    step(checkpoint, "create.mkdir");
    Engine::create(staging / "volume.conf", capacity, block_size, seed,
                   staging / "data", staging / "map", volume_id, checkpoint);
    sync_directory(held.get());
    step(checkpoint, "create.directory-sync");
    lock(parent.get(), LOCK_EX);
    rename_new(staging, final);
    step(checkpoint, "create.rename");
    sync_directory(parent.get());
    step(checkpoint, "create.parent-sync");
}

void delete_volume(const fs::path& directory, const VolumeCheckpoint& checkpoint) {
    const auto final = volume_path(directory);
    auto parent = open_directory(final.parent_path());
    lock(parent.get(), LOCK_EX);
    auto held = open_directory(final);
    lock(held.get(), LOCK_EX | LOCK_NB);
    const auto config = load_config(final / "volume.conf");
    if (config.format_version != 2)
        throw std::invalid_argument("delete requires a version-2 volume directory");
    RecipeReader complete(final / "volume.conf");
    const Pending pending {final.filename().string(), config.volume_id, false};
    auto layout = inspect_layout(final, pending);
    auto files = lock_files(layout);
    const fs::path tombstone = final.string() + ".deleting-" + config.volume_id;
    rename_new(final, tombstone);
    for (auto& file : layout.files) file = tombstone / file.lexically_relative(final);
    for (auto& child : layout.directories) child = tombstone / child.lexically_relative(final);
    step(checkpoint, "delete.rename");
    sync_directory(parent.get());
    lock(parent.get(), LOCK_UN);
    step(checkpoint, "delete.parent-sync");
    remove_layout(tombstone, held.get(), parent.get(), std::move(layout), checkpoint);
}

SweepResult sweep_volumes(const fs::path& root) {
    const auto directory = fs::canonical(root);
    auto parent = open_directory(directory);
    lock(parent.get(), LOCK_SH);
    std::vector<fs::path> entries;
    for (const auto& entry : fs::directory_iterator(directory)) entries.push_back(entry.path());
    std::sort(entries.begin(), entries.end());
    SweepResult result;
    for (const auto& entry : entries) {
        const auto pending = pending_name(entry.filename().string());
        if (!pending || !fs::is_directory(fs::symlink_status(entry))) {
            result.retained.push_back(entry.string() + ": unrecognized lifecycle entry");
            continue;
        }
        try {
            auto held = open_directory(entry);
            lock(held.get(), LOCK_EX | LOCK_NB);
            struct stat status {};
            if (::fstat(held.get(), &status) < 0) fail_errno("stat lifecycle directory");
            if ((status.st_mode & 0077) != 0 || (status.st_uid != ::geteuid() && ::geteuid() != 0))
                throw std::runtime_error("unrecognized lifecycle directory ownership or permissions");
            auto layout = inspect_layout(entry, *pending);
            auto files = lock_files(layout);
            remove_layout(entry, held.get(), parent.get(), std::move(layout), {});
            result.removed.push_back(entry);
        } catch (const std::exception& error) {
            result.retained.push_back(entry.string() + ": " + error.what());
        }
    }
    return result;
}

} // namespace genblock
