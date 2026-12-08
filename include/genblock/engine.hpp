#pragma once

#include "genblock/fd.hpp"
#include "genblock/volume.hpp"

#include <cstdint>
#include <filesystem>
#include <span>
#include <vector>

namespace genblock {

enum class BlockState : uint8_t {
    Generated = 0,
    Written = 1,
    Zero = 2,
    DictionaryBase = 8,
};

struct DictionarySource {
    std::filesystem::path path;
    uint64_t block_count;
};

struct Config {
    uint32_t block_size = 4096;
    uint64_t block_count = 0;
    uint64_t seed = 0;
    std::filesystem::path data_path;
    std::filesystem::path map_path;
    std::vector<DictionarySource> dictionaries;
    unsigned format_version = 1;
    std::string volume_id {};
    std::filesystem::path volume_directory {};
    uint64_t capacity() const { return block_count * block_size; }
};

Config load_config(const std::filesystem::path& config_path);

// Read-only observation while an exclusively claimed, unmounted device is
// quiescent. This deliberately does not acquire the running Engine's locks.
class RecipeReader {
public:
    explicit RecipeReader(const std::filesystem::path& config_path);
    const Config& config() const { return config_; }
    void read_states(uint64_t first, std::span<uint8_t> output) const;
    bool held_by(int pid) const;

private:
    Fd config_fd_, data_fd_, map_fd_;
    Config config_;
};

// All offsets and ranges in the engine are logical blocks, not Linux sectors.
// An Engine owns exclusive advisory locks; calls on one instance are serialized
// by the caller (the adapter has exactly one request-processing thread).
class Engine {
public:
    static void create(const std::filesystem::path& config_path, uint64_t capacity,
                       uint32_t block_size, uint64_t seed,
                       const std::filesystem::path& data_path,
                       const std::filesystem::path& map_path,
                       const std::string& volume_id = {},
                       const VolumeCheckpoint& checkpoint = {});
    explicit Engine(const std::filesystem::path& config_path);
    const Config& config() const { return config_; }
    uint8_t block_state(uint64_t block) const;
    void read_block(uint64_t block, std::span<uint8_t> output) const;
    void write_block(uint64_t block, std::span<const uint8_t> input);
    void discard_blocks(uint64_t first, uint64_t count);
    void zero_blocks(uint64_t first, uint64_t count);
    void assign_dictionary(uint64_t first, uint64_t count, unsigned index);
    unsigned add_dictionary(const std::filesystem::path& path);
    void flush();
    void check_range(uint64_t first, uint64_t count) const;

private:
    struct Dictionary {
        Fd fd;
        uint64_t block_count;
    };
    void generate_block(uint64_t block, std::span<uint8_t> output) const;
    void read_backing_block(uint64_t block, std::span<uint8_t> output) const;
    void read_dictionary_block(uint64_t block, unsigned index,
                               std::span<uint8_t> output) const;
    Dictionary open_dictionary(const std::filesystem::path& path) const;
    void set_block_state(uint64_t block, uint8_t state);
    void change_range(uint64_t first, uint64_t count, uint8_t state);
    void punch_backing_hole(uint64_t first, uint64_t count);
    void punch_hole(int fd, uint64_t offset, uint64_t length);

    Fd volume_fd_;
    Fd config_fd_;
    Config config_;
    Fd data_fd_;
    Fd map_fd_;
    std::vector<Dictionary> dictionaries_;
    uint64_t map_allocation_unit_ = 4096;
    bool warned_punch_ = false;
};

uint64_t parse_number(const std::string& text);

} // namespace genblock
