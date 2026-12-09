#pragma once

#include "genblock/engine.hpp"

#include <optional>

namespace genblock {
void start_ublk(Engine& engine, bool recoverable = false, bool detach_on_signal = false);
void recover_ublk(Engine& engine, bool detach_on_signal = false, bool fail_io = false,
                  bool restart_if_missing = false);
void stop_waiting_ublk(Engine& engine);
void stop_ublk(int device_id, int expected_pid = 0);
void cleanup_ublk(int device_id, int expected_pid);
std::optional<bool> attached_ublk(const RecipeReader& definition);
}
