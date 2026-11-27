#pragma once

#include "genblock/engine.hpp"

namespace genblock {

enum class Operation { Read, Write, Flush, Discard, WriteZeroes };

// Linux request geometry is always expressed in 512-byte sectors, even when
// the advertised logical block size is 4096. Conversion belongs at this edge.
int execute_request(Engine& engine, Operation operation, uint64_t start_sector,
                    uint32_t nr_sectors, std::span<uint8_t> buffer, bool fua = false);

} // namespace genblock
