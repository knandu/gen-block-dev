#include "genblock/request.hpp"

#include <cerrno>
#include <climits>
#include <stdexcept>

namespace genblock {

int execute_request(Engine& engine, Operation operation, uint64_t start_sector,
                    uint32_t nr_sectors, std::span<uint8_t> buffer, bool fua) {
    if (operation == Operation::Flush) {
        engine.flush();
        return 0;
    }
    const uint64_t sectors_per_block = engine.config().block_size / 512;
    if (start_sector % sectors_per_block != 0 || nr_sectors % sectors_per_block != 0)
        throw std::invalid_argument("request is not logical-block aligned");
    const uint64_t first = start_sector / sectors_per_block;
    const uint64_t count = nr_sectors / sectors_per_block;
    engine.check_range(first, count);
    const uint64_t length = static_cast<uint64_t>(nr_sectors) * 512;
    if (length > INT_MAX) throw std::invalid_argument("request exceeds completion size");
    if ((operation == Operation::Read || operation == Operation::Write) && buffer.size() != length)
        throw std::invalid_argument("request buffer size mismatch");
    switch (operation) {
    case Operation::Read:
    case Operation::Write:
        for (uint64_t i = 0; i < count; ++i) {
            auto block = buffer.subspan(static_cast<size_t>(i * engine.config().block_size),
                                        engine.config().block_size);
            if (operation == Operation::Read) engine.read_block(first + i, block);
            else engine.write_block(first + i, block);
        }
        break;
    case Operation::Discard:
        engine.discard_blocks(first, count);
        break;
    case Operation::WriteZeroes:
        engine.zero_blocks(first, count);
        break;
    case Operation::Flush:
        break;
    }
    if (fua) engine.flush();
    return static_cast<int>(length);
}

} // namespace genblock
