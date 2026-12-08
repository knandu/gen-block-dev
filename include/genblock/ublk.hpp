#pragma once

#include "genblock/engine.hpp"

#include <optional>

namespace genblock {
void start_ublk(Engine& engine);
void stop_ublk(int device_id, int expected_pid = 0);
void cleanup_ublk(int device_id, int expected_pid);
std::optional<bool> attached_ublk(const RecipeReader& definition);
}
