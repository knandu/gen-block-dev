#pragma once

#include <cstdint>
#include <filesystem>
#include <functional>
#include <string>
#include <string_view>
#include <vector>

namespace genblock {

using VolumeCheckpoint = std::function<void(std::string_view)>;

bool valid_volume_id(std::string_view id);

void create_volume(const std::filesystem::path& directory, uint64_t capacity,
                   uint32_t block_size, uint64_t seed,
                   const std::string& id = {},
                   const VolumeCheckpoint& checkpoint = {});
void delete_volume(const std::filesystem::path& directory,
                   const VolumeCheckpoint& checkpoint = {});

struct SweepResult {
    std::vector<std::filesystem::path> removed;
    std::vector<std::string> retained;
};

SweepResult sweep_volumes(const std::filesystem::path& root);

} // namespace genblock
