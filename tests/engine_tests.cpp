#include "genblock/engine.hpp"
#include "genblock/request.hpp"

#include <algorithm>
#include <array>
#include <csignal>
#include <fcntl.h>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <limits>
#include <stdexcept>
#include <sys/stat.h>
#include <sys/resource.h>

using genblock::Engine;
using genblock::Operation;
namespace fs = std::filesystem;

namespace {

void check(bool condition, const char* message) {
    if (!condition) throw std::runtime_error(message);
}

template<class Function>
void must_fail(Function function) {
    bool failed = false;
    try { function(); } catch (const std::exception&) { failed = true; }
    check(failed, "expected operation to fail");
}

struct TempDevice {
    fs::path directory;
    fs::path config, data, map;
    explicit TempDevice(uint64_t bytes = 1024 * 1024, uint32_t block_size = 4096, uint64_t seed = 0) {
        const std::string pattern = (fs::temp_directory_path() / "genblock-unit-XXXXXX").string();
        std::vector<char> name(pattern.begin(), pattern.end());
        name.push_back('\0');
        char* path = ::mkdtemp(name.data());
        if (!path) genblock::fail_errno("mkdtemp");
        directory = path;
        config = directory / "device config";
        data = directory / "device data";
        map = directory / "device map";
        try { Engine::create(config, bytes, block_size, seed, data, map); }
        catch (...) { fs::remove_all(directory); throw; }
    }
    ~TempDevice() { std::error_code error; fs::remove_all(directory, error); }
};

std::vector<uint8_t> read(Engine& engine, uint64_t block) {
    std::vector<uint8_t> output(engine.config().block_size);
    engine.read_block(block, output);
    return output;
}

void mutate(const fs::path& path, uint64_t offset, std::span<const uint8_t> bytes) {
    genblock::Fd fd(::open(path.c_str(), O_RDWR | O_CLOEXEC));
    if (fd.get() < 0) genblock::fail_errno("open test file");
    check(::pwrite(fd.get(), bytes.data(), bytes.size(), static_cast<off_t>(offset)) ==
          static_cast<ssize_t>(bytes.size()), "test pwrite failed");
}

struct stat stat_file(const fs::path& path) {
    struct stat st {};
    if (::stat(path.c_str(), &st) < 0) genblock::fail_errno("stat test file");
    return st;
}

void generated() {
    TempDevice device;
    std::vector<uint8_t> expected;
    {
        Engine engine(device.config);
        check(engine.block_state(0) == 0, "untouched state");
        expected = read(engine, 0);
        check(expected == read(engine, 0), "repeat generation");
        check(expected != read(engine, 1), "independent LBA");
        check(std::any_of(expected.begin(), expected.end(), [](auto b) { return b != 0; }), "nonzero generation");
        check(std::any_of(expected.begin(), expected.end(), [&](auto b) { return b != expected[0]; }), "nonconstant generation");
        check(!std::equal(expected.begin(), expected.begin() + 64, expected.begin() + 64),
              "generation must not repeat a constant word pattern");
        const std::array<uint8_t, 8> golden {0xaf, 0xcd, 0x1d, 0x7b, 0x39, 0xa8, 0x20, 0xe2};
        check(std::equal(golden.begin(), golden.end(), expected.begin()), "generator format changed");
        std::vector<uint8_t> stale(4096, 0x55);
        mutate(device.data, 0, stale);
        check(expected == read(engine, 0), "generated must ignore stale allocation");
    }
    Engine reopened(device.config);
    check(expected == read(reopened, 0), "generation after restart");
    TempDevice different(1024 * 1024, 4096, 1);
    Engine other(different.config);
    check(expected != read(other, 0), "device seed independence");
}

void written_zero_discard() {
    TempDevice device;
    std::vector<uint8_t> generated_block;
    std::vector<uint8_t> written(4096, 0xa5);
    {
        Engine engine(device.config);
        generated_block = read(engine, 8);
        const auto neighbor = read(engine, 9);
        engine.write_block(8, written);
        check(engine.block_state(8) == 1, "write state");
        check(read(engine, 8) == written, "written read");
        check(read(engine, 9) == neighbor, "write isolation");
        std::vector<uint8_t> replacement(4096, 0xb6);
        mutate(device.data, 8 * 4096, replacement);
        check(read(engine, 8) == replacement, "state one reads backing");
        engine.flush();
    }
    {
        Engine engine(device.config);
        check(read(engine, 8) == std::vector<uint8_t>(4096, 0xb6), "written restart");
        const auto allocation = stat_file(device.data).st_blocks;
        engine.discard_blocks(8, 1);
        check(engine.block_state(8) == 0, "discard state");
        check(read(engine, 8) == generated_block, "discard generates instead of zero");
        const auto after = stat_file(device.data).st_blocks;
        std::cout << "  backing sectors before/after discard: " << allocation << '/' << after << '\n';
        engine.write_block(8, written);
        engine.zero_blocks(8, 1);
        check(engine.block_state(8) == 2, "write zeroes state");
        check(read(engine, 8) == std::vector<uint8_t>(4096, 0), "zero read");
        mutate(device.data, 8 * 4096, written);
        check(read(engine, 8) == std::vector<uint8_t>(4096, 0), "zero ignores stale backing");
        const auto before_zero = stat_file(device.data).st_blocks;
        engine.zero_blocks(100, 1);
        check(stat_file(device.data).st_blocks == before_zero, "untouched zero does not allocate data");
        engine.flush();
    }
    Engine reopened(device.config);
    check(reopened.block_state(8) == 2 && read(reopened, 8) == std::vector<uint8_t>(4096, 0), "zero restart");
}

void dictionaries() {
    TempDevice device;
    const auto first = device.directory / "corpus with spaces";
    const auto second = device.directory / "second";
    const auto short_file = device.directory / "short";
    {
        std::ofstream output(first, std::ios::binary);
        for (unsigned b = 0; b < 3; ++b) {
            const std::vector<uint8_t> bytes(4096, static_cast<uint8_t>(0x30 + b));
            output.write(reinterpret_cast<const char*>(bytes.data()), static_cast<std::streamsize>(bytes.size()));
        }
        output << "ignored partial tail";
    }
    { std::ofstream output(second, std::ios::binary); output << std::string(4096, 'Z'); }
    { std::ofstream output(short_file, std::ios::binary); output << "too small"; }
    {
        Engine engine(device.config);
        must_fail([&] { engine.add_dictionary(short_file); });
        must_fail([&] { engine.add_dictionary(device.data); });
        check(engine.add_dictionary(first) == 0, "dictionary zero index");
        check(engine.add_dictionary(second) == 1, "dictionary one index");
        engine.write_block(4, std::vector<uint8_t>(4096, 0xcc));
        engine.assign_dictionary(4, 12, 0);
        for (uint64_t block = 4; block < 16; ++block) {
            check(engine.block_state(block) == 8, "dictionary state eight");
            check(read(engine, block) == std::vector<uint8_t>(4096, static_cast<uint8_t>(0x30 + block % 3)),
                  "dictionary logical LBA modulo and ignored tail");
        }
        engine.assign_dictionary(20, 4, 1);
        check(engine.block_state(20) == 9, "dictionary state nine");
        check(read(engine, 23) == std::vector<uint8_t>(4096, 'Z'), "dictionary one contents");
        must_fail([&] { engine.assign_dictionary(0, 1, 2); });
        engine.flush();
    }
    // Growth must not change the registered modulo geometry on restart.
    { std::ofstream output(first, std::ios::binary | std::ios::app); output << std::string(8192, 'G'); }
    Engine reopened(device.config);
    check(read(reopened, 7) == std::vector<uint8_t>(4096, 0x31), "dictionary restart");
    fs::resize_file(first, 0);
    must_fail([&] { read(reopened, 7); });
}

void sparse_and_ranges() {
    TempDevice device(UINT64_C(1) << 40);
    Engine engine(device.config);
    const auto last = engine.config().block_count - 1;
    check(engine.block_state(last) == 0, "large map hole");
    check(read(engine, last) != read(engine, 0), "large LBA generator");
    check(static_cast<uint64_t>(stat_file(device.map).st_size) == engine.config().block_count, "one byte per block");
    check(stat_file(device.map).st_blocks == 0 && stat_file(device.data).st_blocks == 0, "sparse defaults allocation");
    // Cover chunk boundaries and preserve map bytes next to punchable regions.
    engine.zero_blocks(0, 131074);
    engine.discard_blocks(1, 131072);
    check(engine.block_state(0) == 2 && engine.block_state(131073) == 2, "map reclamation preserves neighbors");
    for (uint64_t b : {1ULL, 4095ULL, 4096ULL, 65535ULL, 65536ULL, 131072ULL})
        check(engine.block_state(b) == 0, "multi-chunk discard state");
    engine.discard_blocks(engine.config().block_count, 0);
    must_fail([&] { engine.zero_blocks(last, 2); });
    must_fail([&] { engine.discard_blocks(std::numeric_limits<uint64_t>::max(), 2); });
    must_fail([&] { read(engine, last + 1); });
    must_fail([&] { engine.write_block(0, std::vector<uint8_t>(511)); });
    std::vector<uint8_t> short_buffer(511);
    must_fail([&] { engine.read_block(0, short_buffer); });
}

void errors_and_locking() {
    TempDevice device;
    Engine engine(device.config);
    must_fail([&] { Engine duplicate(device.config); });
    must_fail([&] { Engine::create(device.config, 4096, 4096, 0, device.data, device.map); });
    for (uint8_t state : std::array<uint8_t, 7>{3, 4, 5, 6, 7, 8, 255}) {
        mutate(device.map, 10, {&state, 1});
        must_fail([&] { read(engine, 10); });
    }
    fs::resize_file(device.map, 0);
    must_fail([&] { read(engine, 0); });
    const auto conf = device.directory / "bad-config";
    const auto data = device.directory / "bad-data";
    const auto map = device.directory / "bad-map";
    must_fail([&] { Engine::create(conf, 1024, 4096, 0, data, map); });
    must_fail([&] { Engine::create(conf, 1024, 513, 0, data, map); });
    must_fail([&] { Engine::create(conf, std::numeric_limits<uint64_t>::max(), 4096, 0, data, map); });
    check(!fs::exists(conf), "failed create cleanup");
}

void boundary() {
    for (uint32_t size : {512U, 4096U}) {
        TempDevice device(1024 * 1024 + 511, size);
        Engine engine(device.config);
        check(engine.config().capacity() == 1024 * 1024, "capacity rounds down");
        const uint32_t sectors = size / 512;
        std::vector<uint8_t> buffer(size * 3, 0x5a);
        check(genblock::execute_request(engine, Operation::Write, 5 * sectors, 3 * sectors, buffer, true) ==
              static_cast<int>(buffer.size()), "multi-block write completion");
        std::fill(buffer.begin(), buffer.end(), 0);
        genblock::execute_request(engine, Operation::Read, 5 * sectors, 3 * sectors, buffer);
        check(buffer == std::vector<uint8_t>(size * 3, 0x5a), "multi-block read");
        genblock::execute_request(engine, Operation::Discard, 5 * sectors, sectors, {});
        check(engine.block_state(5) == 0 && engine.block_state(6) == 1, "sector discard conversion");
        genblock::execute_request(engine, Operation::WriteZeroes, 6 * sectors, sectors, {}, true);
        check(engine.block_state(6) == 2 && engine.block_state(7) == 1, "sector zero conversion");
        check(genblock::execute_request(engine, Operation::Flush, 0, 0, {}) == 0, "flush completion");
        must_fail([&] { genblock::execute_request(engine, Operation::Read, 0, sectors, {}); });
        if (size == 4096) {
            must_fail([&] { genblock::execute_request(engine, Operation::Discard, 1, sectors, {}); });
            must_fail([&] { genblock::execute_request(engine, Operation::WriteZeroes, 0, 1, {}); });
            check(engine.block_state(0) == 0, "unaligned requests did not mutate");
        }

    }
}

void failed_write_ordering() {
    TempDevice device;
    Engine engine(device.config);
    const auto expected = read(engine, 10);
    struct rlimit old_limit {};
    if (::getrlimit(RLIMIT_FSIZE, &old_limit) < 0) genblock::fail_errno("getrlimit");
    auto limited = old_limit;
    limited.rlim_cur = 4096;
    const auto handler = std::signal(SIGXFSZ, SIG_IGN);
    if (::setrlimit(RLIMIT_FSIZE, &limited) < 0) genblock::fail_errno("setrlimit");
    bool failed = false;
    try { engine.write_block(10, std::vector<uint8_t>(4096, 0x11)); }
    catch (const std::system_error& error) { failed = error.code().value() == EFBIG; }
    ::setrlimit(RLIMIT_FSIZE, &old_limit);
    std::signal(SIGXFSZ, handler);
    check(failed, "backing write must fail under RLIMIT_FSIZE");
    check(engine.block_state(10) == 0, "failed backing write must not publish state one");
    check(read(engine, 10) == expected, "failed backing write preserves generated contents");
}

void recipe_reader() {
    TempDevice device;
    Engine engine(device.config);
    genblock::RecipeReader reader(device.config);
    std::array<uint8_t, 4> states {};
    reader.read_states(8, states);
    check(states == std::array<uint8_t, 4>{}, "read-only reader sees sparse GENERATED recipes");
    engine.write_block(8, std::vector<uint8_t>(4096, 0x55));
    engine.zero_blocks(9, 1);
    reader.read_states(8, states);
    check(states == std::array<uint8_t, 4>{1, 2, 0, 0}, "reader works while backend locks are held");
    check(reader.held_by(::getpid()), "open definition identities are recognized");
    check(!reader.held_by(-1), "invalid backend identity is rejected");
    const auto count = reader.config().block_count;
    reader.read_states(count - states.size(), states);
    must_fail([&] { reader.read_states(count - 1, states); });
    must_fail([&] { reader.read_states(UINT64_MAX, states); });
    check(::truncate(device.map.c_str(), 0) == 0, "truncate owned test map");
    must_fail([&] { reader.read_states(0, states); });
    must_fail([&] { genblock::RecipeReader truncated(device.config); });
}

void volume_directories() {
    TempDevice legacy;
    const auto volume = legacy.directory / "portable";
    const std::string id = "b4466885-5a14-5f80-baad-181bdaea2b43";
    std::vector<uint8_t> original;
    {
        std::ofstream config(legacy.config);
        config << "genblock 1\ngenerator splitmix64-v1\nblock_size 4096\nblock_count 256\nseed 0\n"
               << "data " << std::quoted(legacy.data.string()) << "\nmap "
               << std::quoted(legacy.map.string()) << '\n';
    }
    {
        Engine old(legacy.config);
        original = read(old, 0);
        const std::array<uint8_t, 8> golden {0xaf, 0xcd, 0x1d, 0x7b, 0x39, 0xa8, 0x20, 0xe2};
        check(std::equal(golden.begin(), golden.end(), original.begin()), "v0.1 golden fixture");
        check(old.config().format_version == 1 && old.config().volume_id.empty(), "legacy identity unchanged");
    }
    genblock::create_volume(volume, 1048576, 4096, 0, id);
    {
        Engine engine(volume);
        check(engine.config().volume_id == id && engine.config().format_version == 2, "explicit UUID");
        check(read(engine, 0) == original, "directory mode preserves seed and generator");
        engine.write_block(3, std::vector<uint8_t>(4096, 0x71));
        engine.zero_blocks(4, 1);
        fs::create_directory(volume / "dictionaries");
        { std::ofstream source(volume / "dictionaries" / "source"); source << std::string(4096, 'D'); }
        check(engine.add_dictionary(volume / "dictionaries" / "source") == 0, "internal dictionary");
        engine.assign_dictionary(5, 1, 0);
        must_fail([&] { engine.add_dictionary(legacy.data); });
        fs::create_symlink(legacy.data, volume / "escape");
        must_fail([&] { engine.add_dictionary(volume / "escape"); });
        fs::remove(volume / "escape");
        must_fail([&] { genblock::delete_volume(volume); });
        check(fs::exists(volume), "busy delete preserves final directory");
        engine.flush();
    }
    const auto moved = legacy.directory / "relocated";
    fs::rename(volume, moved);
    {
        Engine reopened(moved / "volume.conf");
        check(reopened.config().volume_id == id && reopened.config().seed == 0, "identity and seed survive move");
        check(read(reopened, 0) == original, "generated bytes survive move");
        check(read(reopened, 3) == std::vector<uint8_t>(4096, 0x71), "written bytes survive move");
        check(read(reopened, 4) == std::vector<uint8_t>(4096, 0), "zero bytes survive move");
        check(read(reopened, 5) == std::vector<uint8_t>(4096, 'D'), "dictionary survives move");
        genblock::RecipeReader reader(moved);
        std::array<uint8_t, 3> states {};
        reader.read_states(3, states);
        check(states == std::array<uint8_t, 3>{1, 2, 8}, "recipe reader accepts v2");
    }
    genblock::delete_volume(moved);
    check(!fs::exists(moved), "directory deletion removes registered nested dictionaries");
    check(fs::exists(legacy.data), "deletion preserves outside files");

    const auto collision = legacy.directory / "collision";
    must_fail([&] {
        genblock::create_volume(collision, 1048576, 4096, 0, {}, [&](std::string_view point) {
            if (point == "create.directory-sync") fs::create_directory(collision);
        });
    });
    check(fs::is_empty(collision), "no-replace publication preserves even an empty destination");
    const auto swept = genblock::sweep_volumes(legacy.directory);
    check(swept.removed.size() == 1 && fs::is_empty(collision), "sweep removes unpublished volume only");
    must_fail([&] { genblock::create_volume(legacy.directory / "bad", 4096, 4096, 0, "not-a-uuid"); });
}

} // namespace

int main() {
    const std::array<std::pair<const char*, void (*)()>, 9> tests {{
        {"generated", generated}, {"written/zero/discard", written_zero_discard},
        {"dictionaries", dictionaries}, {"sparse/ranges", sparse_and_ranges},
        {"errors/locking", errors_and_locking}, {"request boundary", boundary},
        {"failed write ordering", failed_write_ordering},
        {"read-only recipes", recipe_reader},
        {"volume directories", volume_directories},
    }};
    unsigned failures = 0;
    for (const auto& [name, test] : tests) {
        try { test(); std::cout << "PASS " << name << '\n'; }
        catch (const std::exception& error) {
            ++failures;
            std::cerr << "FAIL " << name << ": " << error.what() << '\n';
        }
    }
    return failures == 0 ? 0 : 1;
}
