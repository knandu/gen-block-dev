#include "genblock/engine.hpp"
#include "genblock/ublk.hpp"

#include <fstream>
#include <fcntl.h>
#include <iostream>
#include <limits>
#include <random>
#include <stdexcept>
#include <string_view>

namespace {

constexpr std::string_view usage =
    "genblock create CONFIG CAPACITY_BYTES [--block-size B] [--seed N] [--data PATH] [--map PATH]\n"
    "genblock create DIRECTORY CAPACITY_BYTES --directory [--block-size B] [--seed N] [--id UUID]\n"
    "genblock delete DIRECTORY             (offline directory volumes only)\n"
    "genblock sweep ROOT                   (remove recognized interrupted operations)\n"
    "genblock info CONFIG\n"
    "genblock inspect CONFIG_OR_DIRECTORY  (read-only JSON)\n"
    "genblock dictionary-add CONFIG FILE\n"
    "genblock assign CONFIG FIRST_BLOCK BLOCK_COUNT generated|zero|dictionary INDEX\n"
    "genblock read CONFIG BLOCK OUTPUT_FILE\n"
    "genblock write CONFIG BLOCK INPUT_FILE\n"
    "genblock start CONFIG [--recoverable] [--detach-on-signal]\n"
    "genblock recover --volume DIRECTORY [--detach-on-signal] [--fail-io] [--restart-if-missing]\n"
    "genblock stop --volume DIRECTORY      (delete a waiting recoverable device)\n"
    "genblock stop DEVICE_ID [--expected-pid PID] (unmount first)\n"
    "genblock cleanup DEVICE_ID --expected-pid PID (inactive startup leftovers only)\n"
    "Numbers are unsigned decimal; capacity is rounded down to whole blocks.\n";

unsigned small_number(const std::string& text) {
    const auto value = genblock::parse_number(text);
    if (value > std::numeric_limits<unsigned>::max()) throw std::invalid_argument("integer too large");
    return static_cast<unsigned>(value);
}

void require_args(int argc, int expected) {
    if (argc != expected) throw std::invalid_argument("incorrect argument count; use --help");
}

} // namespace

int main(int argc, char** argv) {
    try {
        if (argc == 2 && std::string_view(argv[1]) == "--help") {
            std::cout << usage;
            return 0;
        }
        if (argc < 3) throw std::invalid_argument("missing command/config; use --help");
        const std::string command = argv[1];
        if (command == "create") {
            if (argc < 4) throw std::invalid_argument("invalid create arguments");
            uint32_t block_size = 4096;
            std::random_device random;
            uint64_t seed = (static_cast<uint64_t>(random()) << 32) ^ random();
            std::filesystem::path data = std::string(argv[2]) + ".data";
            std::filesystem::path map = std::string(argv[2]) + ".map";
            std::string id;
            bool directory = false, custom_paths = false, explicit_id = false;
            for (int i = 4; i < argc; ++i) {
                const std::string option = argv[i];
                if (option == "--directory") { directory = true; continue; }
                if (++i == argc) throw std::invalid_argument("missing value for " + option);
                if (option == "--block-size") block_size = small_number(argv[i]);
                else if (option == "--seed") seed = genblock::parse_number(argv[i]);
                else if (option == "--data") { data = argv[i]; custom_paths = true; }
                else if (option == "--map") { map = argv[i]; custom_paths = true; }
                else if (option == "--id") { id = argv[i]; explicit_id = true; }
                else throw std::invalid_argument("unknown option " + option);
            }
            if (explicit_id && (!directory || !genblock::valid_volume_id(id)))
                throw std::invalid_argument("--id requires directory mode and a valid UUID");
            if (directory) {
                if (custom_paths) throw std::invalid_argument("directory volumes have fixed data and map paths");
                genblock::create_volume(argv[2], genblock::parse_number(argv[3]), block_size, seed, id);
            } else {
                genblock::Engine::create(argv[2], genblock::parse_number(argv[3]), block_size, seed, data, map);
            }
            genblock::Engine engine(argv[2]);
            std::cout << "created " << engine.config().capacity() << " bytes, "
                      << engine.config().block_count << " blocks, seed " << engine.config().seed << '\n';
            if (directory) std::cout << "volume_id " << engine.config().volume_id << '\n';
            return 0;
        }
        if (command == "delete") {
            require_args(argc, 3);
            genblock::delete_volume(argv[2]);
            return 0;
        }
        if (command == "sweep") {
            require_args(argc, 3);
            const auto result = genblock::sweep_volumes(argv[2]);
            for (const auto& path : result.removed) std::cout << "removed " << path << '\n';
            for (const auto& reason : result.retained) std::cout << "kept " << reason << '\n';
            return 0;
        }
        if (command == "inspect") {
            require_args(argc, 3);
            const genblock::RecipeReader definition(argv[2]);
            const auto& config = definition.config();
            std::optional<bool> attached;
#ifdef GENBLOCK_WITH_UBLK
            attached = genblock::attached_ublk(definition);
#endif
            std::cout << "{\n  \"format_version\": " << config.format_version
                      << ",\n  \"volume_id\": ";
            if (config.volume_id.empty()) std::cout << "null";
            else std::cout << '"' << config.volume_id << '"';
            std::cout << ",\n  \"seed\": " << config.seed
                      << ",\n  \"block_size\": " << config.block_size
                      << ",\n  \"block_count\": " << config.block_count
                      << ",\n  \"size_bytes\": " << config.capacity()
                      << ",\n  \"generator\": \"splitmix64-v1\""
                      << ",\n  \"attached\": " << (attached ? (*attached ? "true" : "false") : "null")
                      << "\n}\n";
            return 0;
        }
        if (command == "recover" || (command == "stop" && std::string_view(argv[2]) == "--volume")) {
            if (argc < 4 || std::string_view(argv[2]) != "--volume")
                throw std::invalid_argument("use recover --volume DIR [--detach-on-signal] [--fail-io] or stop --volume DIR");
            bool detach = false, fail_io = false, restart = false;
            for (int i = 4; i < argc; ++i) {
                const std::string_view option = argv[i];
                if (command == "recover" && option == "--detach-on-signal" && !detach) detach = true;
                else if (command == "recover" && option == "--fail-io" && !fail_io) fail_io = true;
                else if (command == "recover" && option == "--restart-if-missing" && !restart) restart = true;
                else throw std::invalid_argument("invalid recovery option");
            }
            genblock::Engine engine(argv[3]);
#ifdef GENBLOCK_WITH_UBLK
            if (command == "recover") genblock::recover_ublk(engine, detach, fail_io, restart);
            else genblock::stop_waiting_ublk(engine);
#else
            throw std::runtime_error("built without libublksrv support");
#endif
            return 0;
        }
        if (command == "stop" || command == "cleanup") {
            unsigned expected_pid = 0;
            if (argc == 5 && std::string_view(argv[3]) == "--expected-pid") {
                expected_pid = small_number(argv[4]);
                if (expected_pid == 0 || expected_pid > static_cast<unsigned>(std::numeric_limits<int>::max()))
                    throw std::invalid_argument("invalid expected PID");
            } else {
                require_args(argc, 3);
            }
            const auto id = small_number(argv[2]);
            if (command == "cleanup" && expected_pid == 0)
                throw std::invalid_argument("cleanup requires --expected-pid");
            if (id > static_cast<unsigned>(std::numeric_limits<int>::max()))
                throw std::invalid_argument("device ID too large");
#ifdef GENBLOCK_WITH_UBLK
            if (command == "cleanup")
                genblock::cleanup_ublk(static_cast<int>(id), static_cast<int>(expected_pid));
            else
                genblock::stop_ublk(static_cast<int>(id), static_cast<int>(expected_pid));
#else
            throw std::runtime_error("built without libublksrv support");
#endif
            return 0;
        }
        genblock::Engine engine(argv[2]);
        if (command == "info") {
            require_args(argc, 3);
            const auto& c = engine.config();
            std::cout << "capacity " << c.capacity() << "\nblock_size " << c.block_size
                      << "\nblock_count " << c.block_count << "\nseed " << c.seed
                      << "\ndata " << c.data_path << "\nmap " << c.map_path << '\n';
            if (c.format_version == 2)
                std::cout << "format 2\nvolume_id " << c.volume_id << '\n';
            for (size_t i = 0; i < c.dictionaries.size(); ++i)
                std::cout << "dictionary " << i << ' ' << c.dictionaries[i].block_count
                          << " blocks " << c.dictionaries[i].path << '\n';
        } else if (command == "dictionary-add") {
            require_args(argc, 4);
            std::cout << "dictionary " << engine.add_dictionary(argv[3]) << '\n';
        } else if (command == "assign") {
            if (argc != 6 && argc != 7) throw std::invalid_argument("invalid assign arguments");
            const auto first = genblock::parse_number(argv[3]);
            const auto count = genblock::parse_number(argv[4]);
            const std::string state = argv[5];
            if (state == "generated" && argc == 6) engine.discard_blocks(first, count);
            else if (state == "zero" && argc == 6) engine.zero_blocks(first, count);
            else if (state == "dictionary" && argc == 7) engine.assign_dictionary(first, count, small_number(argv[6]));
            else throw std::invalid_argument("invalid assignment state");
            engine.flush();
        } else if (command == "read" || command == "write") {
            require_args(argc, 5);
            const auto block = genblock::parse_number(argv[3]);
            std::vector<uint8_t> buffer(engine.config().block_size);
            if (command == "read") {
                engine.read_block(block, buffer);
                // Do not accidentally truncate a backing/config/dictionary
                // file: the output must be a new file.
                genblock::Fd output(::open(argv[4], O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC, 0600));
                if (output.get() < 0) genblock::fail_errno("create output");
                size_t done = 0;
                while (done < buffer.size()) {
                    const auto n = ::write(output.get(), buffer.data() + done, buffer.size() - done);
                    if (n < 0) {
                        if (errno == EINTR) continue;
                        genblock::fail_errno("write output");
                    }
                    if (n == 0) throw std::runtime_error("output write made no progress");
                    done += static_cast<size_t>(n);
                }
            } else {
                std::ifstream input(argv[4], std::ios::binary);
                if (!input.read(reinterpret_cast<char*>(buffer.data()), static_cast<std::streamsize>(buffer.size())) ||
                    input.peek() != std::char_traits<char>::eof())
                    throw std::invalid_argument("input must contain exactly one complete block");
                engine.write_block(block, buffer);
                engine.flush();
            }
        } else if (command == "start") {
            bool recoverable = false, detach = false;
            for (int i = 3; i < argc; ++i) {
                if (std::string_view(argv[i]) == "--recoverable" && !recoverable) recoverable = true;
                else if (std::string_view(argv[i]) == "--detach-on-signal" && !detach) detach = true;
                else throw std::invalid_argument("unknown or repeated start option");
            }
            if (detach && !recoverable)
                throw std::invalid_argument("--detach-on-signal requires --recoverable");
#ifdef GENBLOCK_WITH_UBLK
            genblock::start_ublk(engine, recoverable, detach);
#else
            throw std::runtime_error("built without libublksrv support");
#endif
        } else {
            throw std::invalid_argument("unknown command; use --help");
        }
        return 0;
    } catch (const std::exception& error) {
        std::cerr << "genblock: " << error.what() << '\n';
        return 1;
    }
}
