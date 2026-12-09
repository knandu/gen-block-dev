#include "genblock/ublk.hpp"
#include "genblock/request.hpp"

#include <ublksrv.h>
#include <ublksrv_utils.h>

#include <atomic>
#include <array>
#include <bit>
#include <csignal>
#include <cstdlib>
#include <cstring>
#include <exception>
#include <future>
#include <fcntl.h>
#include <fstream>
#include <iomanip>
#include <iostream>
#include <memory>
#include <limits>
#include <mutex>
#include <sstream>
#include <sys/random.h>
#include <sys/stat.h>
#include <pthread.h>
#include <thread>

namespace genblock {
namespace {

constexpr unsigned io_buffer_bytes = 512 * 1024;
constexpr const char* target_name = "genblock";
constexpr const char* runtime_name = ".genblock-runtime";
constexpr uint64_t recovery_flags = UBLK_F_USER_RECOVERY | UBLK_F_USER_RECOVERY_REISSUE;

struct Context {
    Engine& engine;
    std::mutex io;
    bool fail_io = false;
    struct FreeBuffer {
        void operator()(void* buffer) const { std::free(buffer); }
    };
    std::array<std::unique_ptr<void, FreeBuffer>, 16> buffers;

    Context(Engine& volume, bool fail) : engine(volume), fail_io(fail) {
        for (auto& buffer : buffers) {
            void* allocation = nullptr;
            const int error = ::posix_memalign(&allocation, static_cast<size_t>(::getpagesize()),
                                               io_buffer_bytes);
            if (error) throw std::system_error(error, std::generic_category(), "allocate I/O buffer");
            buffer.reset(allocation);
        }
    }
};

void check_result(int result, const char* operation) {
    if (result < 0) throw std::system_error(-result, std::generic_category(), operation);
}

int init_target(ublksrv_dev* dev, int type, int, char**) {
    const auto* ctrl = ublksrv_get_ctrl_dev(dev);
    auto* context = static_cast<Context*>(ublksrv_ctrl_get_priv_data(ctrl));
    auto* engine = &context->engine;
    dev->tgt.dev_size = engine->config().capacity();
    dev->tgt.tgt_ring_depth = ublksrv_ctrl_get_dev_info(ctrl)->queue_depth;
    dev->tgt.tgt_data = context;
    dev->tgt.nr_fds = 0;
    ublksrv_tgt_base_json base {};
    std::strcpy(base.name, target_name);
    base.type = type;
    base.dev_size = dev->tgt.dev_size;
    int result = ublk_json_write_dev_info(ctrl);
    if (result < 0) return result;
    result = ublk_json_write_target_base(ctrl, &base);
    // JSON writers return byte counts; init_tgt requires zero on success.
    return result < 0 ? result : 0;
}

int handle_request(const ublksrv_queue* queue, const ublk_io_data* data) {
    int result = -EIO;
    try {
        auto& context = *static_cast<Context*>(queue->dev->tgt.tgt_data);
        const std::lock_guard guard(context.io);
        if (context.fail_io) {
            ublksrv_complete_io(queue, data->tag, -EIO);
            return 0;
        }
        auto& engine = context.engine;
        const auto& io = *data->iod;
        Operation operation;
        switch (ublksrv_get_op(&io)) {
        case UBLK_IO_OP_READ: operation = Operation::Read; break;
        case UBLK_IO_OP_WRITE: operation = Operation::Write; break;
        case UBLK_IO_OP_FLUSH: operation = Operation::Flush; break;
        case UBLK_IO_OP_DISCARD: operation = Operation::Discard; break;
        case UBLK_IO_OP_WRITE_ZEROES: operation = Operation::WriteZeroes; break;
        default:
            ublksrv_complete_io(queue, data->tag, -EOPNOTSUPP);
            return 0;
        }
        std::span<uint8_t> buffer;
        if (operation == Operation::Read || operation == Operation::Write) {
            const uint64_t size = static_cast<uint64_t>(io.nr_sectors) * 512;
            if (size > io_buffer_bytes || (size != 0 && io.addr == 0))
                throw std::invalid_argument("invalid ublk request buffer");
            buffer = {reinterpret_cast<uint8_t*>(static_cast<uintptr_t>(io.addr)),
                      static_cast<size_t>(size)};
        }
        result = execute_request(engine, operation, io.start_sector, io.nr_sectors,
                                 buffer, (io.op_flags & UBLK_IO_F_FUA) != 0);
#ifdef GENBLOCK_RECOVERY_TEST_HOOKS
        if (const char* gate = std::getenv("GENBLOCK_TEST_IO_GATE")) {
            std::string armed;
            std::ifstream(gate) >> armed;
            const char* name = operation == Operation::Write ? "write" :
                operation == Operation::Discard ? "discard" :
                operation == Operation::WriteZeroes ? "zero" : "";
            if (*name) {
                std::ofstream(std::string(gate) + ".applied", std::ios::app)
                    << ::getpid() << ' ' << name << ' ' << io.start_sector << '\n';
            }
            if (armed == name && !armed.empty()) {
                std::ofstream(std::string(gate) + ".entered") << armed << std::endl;
                while (std::filesystem::exists(gate)) ::usleep(1000);
            }
        }
#endif
    } catch (const std::system_error& error) {
        result = -error.code().value();
        std::cerr << "ublk I/O: " << error.what() << '\n';
    } catch (const std::invalid_argument& error) {
        result = -EINVAL;
        std::cerr << "ublk I/O: " << error.what() << '\n';
    } catch (const std::out_of_range& error) {
        result = -EINVAL;
        std::cerr << "ublk I/O: " << error.what() << '\n';
    } catch (const std::exception& error) {
        std::cerr << "ublk I/O: " << error.what() << '\n';
    }
    // The libublksrv callback return value is ignored; explicitly complete
    // every tag, including errors. No C++ exception crosses the C API.
    ublksrv_complete_io(queue, data->tag, result);
    return 0;
}

ublksrv_tgt_type make_target() {
    ublksrv_tgt_type target {};
    target.name = target_name;
    target.init_tgt = init_target;
    target.handle_io_async = handle_request;
    target.alloc_io_buf = [](const ublksrv_queue* queue, int tag, int size) -> void* {
        auto& context = *static_cast<Context*>(queue->dev->tgt.tgt_data);
        if (tag < 0 || static_cast<size_t>(tag) >= context.buffers.size() ||
            size < 0 || static_cast<unsigned>(size) > io_buffer_bytes) return nullptr;
        return context.buffers[static_cast<size_t>(tag)].get();
    };
    target.free_io_buf = [](const ublksrv_queue*, void*, int) {};
    return target;
}

const ublksrv_tgt_type target = make_target();

struct ControlDeleter {
    void operator()(ublksrv_ctrl_dev* dev) const { ublksrv_ctrl_deinit(dev); }
};
using Control = std::unique_ptr<ublksrv_ctrl_dev, ControlDeleter>;

Control control_device(int id, bool recovering = false, uint64_t flags = 0) {
    ublksrv_dev_data data {};
    data.dev_id = id;
    data.max_io_buf_bytes = io_buffer_bytes;
    data.nr_hw_queues = 1;
    data.queue_depth = 16;
    data.tgt_type = target_name;
    data.tgt_ops = &target;
    data.run_dir = ublksrv_get_pid_dir();
    data.flags = flags;
    Control control(recovering ? ublksrv_ctrl_recover_init(&data) : ublksrv_ctrl_init(&data));
    if (!control)
        throw std::runtime_error("cannot initialize ublk control; need /dev/ublk-control, "
                                 "io_uring support, and permission (normally root)");
    return control;
}

ublk_params device_params(const Config& config) {
    ublk_params params {};
    params.types = UBLK_PARAM_TYPE_BASIC | UBLK_PARAM_TYPE_DISCARD;
    params.basic.attrs = UBLK_ATTR_VOLATILE_CACHE | UBLK_ATTR_FUA;
    const auto shift = static_cast<__u8>(std::countr_zero(config.block_size));
    params.basic.logical_bs_shift = shift;
    params.basic.physical_bs_shift = shift;
    params.basic.io_min_shift = shift;
    params.basic.io_opt_shift = shift;
    params.basic.max_sectors = io_buffer_bytes / 512;
    params.basic.dev_sectors = config.capacity() / 512;
    params.discard.discard_granularity = config.block_size;
    params.discard.max_discard_sectors = (1U << 21);
    params.discard.max_write_zeroes_sectors = (1U << 21);
    params.discard.max_discard_segments = 1;
    return params;
}

using Parameters = std::array<uint64_t, 14>;
Parameters parameters(const ublk_params& p) {
    return {p.basic.attrs, p.basic.logical_bs_shift, p.basic.physical_bs_shift,
        p.basic.io_opt_shift, p.basic.io_min_shift, p.basic.max_sectors,
        p.basic.chunk_sectors, p.basic.dev_sectors, p.basic.virt_boundary_mask,
        p.discard.discard_alignment, p.discard.discard_granularity,
        p.discard.max_discard_sectors, p.discard.max_write_zeroes_sectors,
        p.discard.max_discard_segments};
}

struct Runtime {
    std::string volume_id, boot_id;
    int device_id = -1, server_pid = 0, pending_pid = 0;
    uint64_t diskseq = 0, flags = 0, queues = 0, depth = 0, max_io_bytes = 0;
    Parameters params {};
};

std::string boot_id() {
    std::string id;
    if (!(std::ifstream("/proc/sys/kernel/random/boot_id") >> id) || !valid_volume_id(id))
        throw std::runtime_error("cannot identify the current boot");
    return id;
}

uint64_t disk_sequence(int id) {
    std::string value;
    if (!(std::ifstream("/sys/block/ublkb" + std::to_string(id) + "/diskseq") >> value))
        throw std::runtime_error("cannot identify the ublk device incarnation");
    return parse_number(value);
}

std::filesystem::path runtime_path(const Config& config) {
    if (config.format_version != 2 || config.volume_id.empty() || config.volume_directory.empty())
        throw std::runtime_error("user recovery requires a genblock 2 volume directory");
    return config.volume_directory / runtime_name;
}

Runtime read_runtime(const Config& config) {
    const auto path = runtime_path(config);
    Fd fd(::open(path.c_str(), O_RDONLY | O_NOFOLLOW | O_CLOEXEC));
    if (fd.get() < 0) fail_errno("open recovery runtime record");
    struct stat status {};
    if (::fstat(fd.get(), &status) < 0) fail_errno("stat recovery runtime record");
    if (!S_ISREG(status.st_mode) || status.st_size < 0 || status.st_size > 4096)
        throw std::runtime_error("invalid recovery runtime record");
    std::string text(static_cast<size_t>(status.st_size), '\0');
    size_t done = 0;
    while (done != text.size()) {
        const auto n = ::read(fd.get(), text.data() + done, text.size() - done);
        if (n < 0 && errno == EINTR) continue;
        if (n <= 0) throw std::runtime_error("cannot read recovery runtime record");
        done += static_cast<size_t>(n);
    }
    std::istringstream input(text);
    const auto field = [&](const char* key) {
        std::string actual, value;
        if (!(input >> actual >> value) || actual != key)
            throw std::runtime_error("corrupt recovery runtime record");
        return value;
    };
    const auto number = [&](const char* key) { return parse_number(field(key)); };
    const auto pid = [&](const char* key) {
        const auto value = number(key);
        if (value > static_cast<uint64_t>(std::numeric_limits<int>::max()))
            throw std::runtime_error("invalid runtime process/device ID");
        return static_cast<int>(value);
    };
    if (field("genblock-runtime") != "1") throw std::runtime_error("unsupported runtime format");
    Runtime r;
    r.volume_id = field("volume_id");
    r.device_id = pid("device_id");
    r.server_pid = pid("server_pid");
    r.pending_pid = pid("pending_pid");
    r.boot_id = field("boot_id");
    r.diskseq = number("diskseq");
    r.flags = number("flags");
    r.queues = number("queues");
    r.depth = number("queue_depth");
    r.max_io_bytes = number("max_io_bytes");
    if (field("parameters") != "14") throw std::runtime_error("invalid runtime parameters");
    for (auto& value : r.params) {
        std::string token;
        if (!(input >> token)) throw std::runtime_error("missing runtime parameters");
        value = parse_number(token);
    }
    std::string extra;
    if (input >> extra || !valid_volume_id(r.volume_id) || !valid_volume_id(r.boot_id) ||
        r.server_pid <= 0 || r.diskseq == 0)
        throw std::runtime_error("corrupt recovery runtime record");
    return r;
}

void write_runtime(const Config& config, const Runtime& r) {
    const auto path = runtime_path(config);
    std::ostringstream text;
    text << "genblock-runtime 1\nvolume_id " << r.volume_id << "\ndevice_id " << r.device_id
         << "\nserver_pid " << r.server_pid << "\npending_pid " << r.pending_pid
         << "\nboot_id " << r.boot_id << "\ndiskseq " << r.diskseq << "\nflags " << r.flags
         << "\nqueues " << r.queues << "\nqueue_depth " << r.depth
         << "\nmax_io_bytes " << r.max_io_bytes << "\nparameters 14";
    for (const auto value : r.params) text << ' ' << value;
    text << '\n';
    const auto contents = text.str();
    Fd directory(::open(config.volume_directory.c_str(), O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_CLOEXEC));
    if (directory.get() < 0) fail_errno("open runtime directory");
    uint64_t random = 0;
    if (::getrandom(&random, sizeof(random), 0) != sizeof(random)) fail_errno("runtime temporary name");
    const auto temporary = std::string(runtime_name) + ".tmp-" + std::to_string(random);
    Fd fd(::openat(directory.get(), temporary.c_str(), O_WRONLY | O_CREAT | O_EXCL | O_CLOEXEC, 0600));
    if (fd.get() < 0) fail_errno("create runtime temporary");
    try {
        size_t done = 0;
        while (done != contents.size()) {
            const auto n = ::write(fd.get(), contents.data() + done, contents.size() - done);
            if (n < 0 && errno == EINTR) continue;
            if (n <= 0) fail_errno("write runtime record");
            done += static_cast<size_t>(n);
        }
        if (::fsync(fd.get()) < 0) fail_errno("sync runtime record");
        if (::renameat(directory.get(), temporary.c_str(), directory.get(), path.filename().c_str()) < 0)
            fail_errno("publish runtime record");
        if (::fsync(directory.get()) < 0) fail_errno("sync runtime directory");
    } catch (...) {
        ::unlinkat(directory.get(), temporary.c_str(), 0);
        throw;
    }
}

void remove_runtime(const Config& config) {
    const auto path = runtime_path(config);
    if (::unlink(path.c_str()) < 0 && errno != ENOENT) fail_errno("remove recovery runtime record");
    Fd directory(::open(config.volume_directory.c_str(), O_RDONLY | O_DIRECTORY | O_CLOEXEC));
    if (directory.get() < 0 || ::fsync(directory.get()) < 0) fail_errno("sync runtime removal");
}

void validate_record(const Config& config, const Runtime& r) {
    if (r.volume_id != config.volume_id) throw std::runtime_error("recovery volume UUID mismatch");
    if (r.params != parameters(device_params(config)) || (r.flags & recovery_flags) != recovery_flags ||
        r.queues != 1 || r.depth != 16 || r.max_io_bytes != io_buffer_bytes)
        throw std::runtime_error("recovery device parameters mismatch");
}

void validate_runtime(const Config& config, const Runtime& r, Control& control) {
    validate_record(config, r);
    if (r.boot_id != boot_id()) throw std::runtime_error("recovery record belongs to another boot");
    check_result(ublksrv_ctrl_get_info(control.get()), "UBLK GET_INFO (recovery record)");
    const auto& info = *ublksrv_ctrl_get_dev_info(control.get());
    if (info.state != UBLK_S_DEV_QUIESCED)
        throw std::runtime_error("device is not waiting for recovery");
    if ((info.flags & recovery_flags) != recovery_flags)
        throw std::runtime_error("device was not created with user recovery and reissue enabled");
    if (info.ublksrv_pid != r.server_pid &&
        (r.pending_pid == 0 || info.ublksrv_pid != r.pending_pid))
        throw std::runtime_error("recovery server PID mismatch");
    if (info.dev_id != static_cast<unsigned>(r.device_id) || disk_sequence(r.device_id) != r.diskseq)
        throw std::runtime_error("recovery device incarnation mismatch");
    ublk_params actual {};
    actual.len = sizeof(actual);
    check_result(ublksrv_ctrl_get_params(control.get(), &actual), "UBLK GET_PARAMS");
    // libublksrv 1.9 can return zero even when GET_PARAMS fails.
    const auto required = UBLK_PARAM_TYPE_BASIC | UBLK_PARAM_TYPE_DISCARD;
    if ((actual.types & required) != required || parameters(actual) != r.params ||
        r.params != parameters(device_params(config)) || info.flags != r.flags ||
        info.nr_hw_queues != r.queues || info.queue_depth != r.depth ||
        info.max_io_buf_bytes != r.max_io_bytes || info.nr_hw_queues != 1 ||
        info.queue_depth != 16 || info.max_io_buf_bytes != io_buffer_bytes)
        throw std::runtime_error("recovery device parameters mismatch");
}

bool discard_stale_runtime(const Config& config) {
    const auto path = runtime_path(config);
    if (!std::filesystem::exists(std::filesystem::symlink_status(path))) return true;
    const auto record = read_runtime(config);
    validate_record(config, record);
    auto control = control_device(record.device_id);
    const int result = ublksrv_ctrl_get_info(control.get());
    bool missing = result == -ENOENT || result == -ENODEV;
    if (result == -EOPNOTSUPP) {
        // v1.9's legacy-opcode fallback can mask ENODEV as EOPNOTSUPP.
        // Require working control access and authoritative sysfs absence.
        __u64 features = 0;
        check_result(ublksrv_ctrl_get_features(control.get(), &features), "UBLK GET_FEATURES");
        const std::filesystem::path directory("/sys/class/ublk-char");
        if (!std::filesystem::is_directory(directory))
            throw std::runtime_error("cannot classify missing device: ublk sysfs unavailable");
        std::error_code error;
        const auto status = std::filesystem::symlink_status(
            directory / ("ublkc" + std::to_string(record.device_id)), error);
        if (error && error != std::errc::no_such_file_or_directory)
            throw std::system_error(error, "classify ublk allocation");
        missing = status.type() == std::filesystem::file_type::not_found;
    }
    if (!missing) check_result(result, "UBLK GET_INFO (restart classification)");
    const bool previous_boot = record.boot_id != boot_id();
    const bool reused = !missing && disk_sequence(record.device_id) != record.diskseq;
    if (!missing && !previous_boot && !reused) return false;
    // Engine holds the volume's exclusive locks. Never stop or attach the
    // allocation now using the old ID; ADD_DEV will choose an available ID.
    std::cerr << "reconcile: " << (missing ? "device missing" :
        previous_boot ? "record from previous boot" : "device ID reused")
        << "; discarding stale runtime record and starting a fresh device\n";
    remove_runtime(config);
    return true;
}

// Handle signals in ordinary control-thread context, never call libublksrv,
// iostreams, or filesystem code from an async signal handler.
class SignalMask {
public:
    SignalMask() {
        ::sigemptyset(&set);
        ::sigaddset(&set, SIGINT);
        ::sigaddset(&set, SIGTERM);
        check_result(-::pthread_sigmask(SIG_BLOCK, &set, &old_), "pthread_sigmask");
    }
    ~SignalMask() { ::pthread_sigmask(SIG_SETMASK, &old_, nullptr); }
    sigset_t set {};
private:
    sigset_t old_ {};
};

// STOP cancels FETCH requests even before START. Close the character device
// before DEL: DEL waits for its last reference, including our own handle.
class Session {
public:
    Session(Control& control, const Config& config) : control_(control), config_(config) {}
    ~Session() {
        if (added && preserve_on_error && std::uncaught_exceptions() != 0) {
            std::cerr << "recovery failed after takeover; preserving device for another recovery\n";
            std::_Exit(1);
        }
        if (added) {
            const int result = ublksrv_ctrl_stop_dev(control_.get());
            if (result < 0) std::cerr << "warning: stop failed: " << result << '\n';
        }
        if (worker.joinable()) worker.join();
        if (dev) ublksrv_dev_deinit(dev);
        if (added) {
            const int result = ublksrv_ctrl_del_dev(control_.get());
            if (result < 0) std::cerr << "warning: delete failed: " << result << '\n';
            else if (runtime) {
                try { remove_runtime(config_); }
                catch (const std::exception& error) { std::cerr << error.what() << '\n'; }
            }
        }
    }
    const ublksrv_dev* dev = nullptr;
    std::thread worker;
    bool added = false;
    bool runtime = false;
    bool preserve_on_error = false;
private:
    Control& control_;
    const Config& config_;
};

} // namespace

void run_ublk(Engine& engine, bool recoverable, bool detach_on_signal, bool recovering,
              bool fail_io = false, bool recreated = false) {
    SignalMask signals;
    const auto& config = engine.config();
    Runtime record;
    if (recoverable) {
        const auto path = runtime_path(config);
        if (recovering) record = read_runtime(config);
        else if (std::filesystem::exists(std::filesystem::symlink_status(path)))
            throw std::runtime_error("recovery runtime record already exists; recover or stop that device first");
    }
    auto control = control_device(recovering ? record.device_id : -1, recovering,
                                   recoverable ? recovery_flags : 0);
    if (recovering) validate_runtime(config, record, control);
    else if (recoverable) {
        __u64 features = 0;
        check_result(ublksrv_ctrl_get_features(control.get(), &features), "UBLK GET_FEATURES");
        if ((features & recovery_flags) != recovery_flags)
            throw std::runtime_error("kernel does not support user recovery with reissue");
    }
    // These must outlive Session: its error-path destructor joins a worker
    // that still references them.
    std::promise<int> ready;
    auto initialized = ready.get_future();
    std::atomic<bool> done = false;
    std::atomic<int> queue_error = 0;
    Context context(engine, fail_io);
    Session session(control, config);
    ublksrv_ctrl_set_priv_data(control.get(), &context);
    if (!recovering) {
        check_result(ublksrv_ctrl_add_dev(control.get()), "UBLK ADD_DEV");
        session.added = true;
    }
    check_result(ublksrv_ctrl_get_affinity(control.get()), "UBLK GET_AFFINITY");
    std::filesystem::create_directories(ublksrv_get_pid_dir());
    auto params = device_params(config);
    check_result(ublk_json_write_dev_info(control.get()), "prepare runtime JSON");
    check_result(ublk_json_write_params(control.get(), &params), "store parameters");
    if (!recovering) check_result(ublksrv_ctrl_set_params(control.get(), &params), "UBLK SET_PARAMS");

    session.worker = std::thread([&] {
        const ublksrv_queue* queue = nullptr;
        try {
            if (recovering) {
                const int result = ublksrv_ctrl_start_recovery(control.get());
                if (result == -EINVAL)
                    throw std::runtime_error("stuck recovery: kernel refused START_RECOVERY (EINVAL); "
                                             "interrupted queue setup requires operator action");
                check_result(result, "UBLK START_RECOVERY");
                session.added = true;
                session.runtime = true;
                session.preserve_on_error = true;
#ifdef GENBLOCK_RECOVERY_TEST_HOOKS
                if (std::getenv("GENBLOCK_TEST_FAIL_RECOVERY"))
                    throw std::runtime_error("injected post-takeover recovery failure");
#endif
            }
            session.dev = ublksrv_dev_init(control.get());
            if (!session.dev) throw std::runtime_error("ublksrv_dev_init failed");
            queue = ublksrv_queue_init(session.dev, 0, nullptr);
            if (!queue) throw std::runtime_error("ublk queue initialization failed");
        } catch (...) {
            ready.set_exception(std::current_exception());
            done = true;
            return;
        }
        int result = ublk_json_write_queue_info(control.get(), 0, ublksrv_gettid());
        if (result >= 0) result = ublk_tgt_store_dev_data(session.dev);
        ready.set_value(result);
        if (result >= 0) {
            while (!ublksrv_queue_is_done(queue)) {
                result = ublksrv_process_io(queue);
                if (result < 0) {
                    if (result != -ENODEV) queue_error = result;
                    break;
                }
            }
        }
        ublksrv_queue_deinit(queue);
        done = true;
    });
    check_result(initialized.get(), "ublk queue initialization");
    // Queue thread must process requests while START scans partitions; starting
    // before the worker is ready can deadlock device creation.
    if (recovering) {
        // Persist both possible kernel PIDs across the END_RECOVERY boundary.
        // diskseq + boot_id bind this transition to the same device incarnation.
        record.pending_pid = static_cast<int>(::getpid());
        write_runtime(config, record);
        check_result(ublksrv_ctrl_end_recovery(control.get(), record.pending_pid), "UBLK END_RECOVERY");
    } else {
        check_result(ublksrv_ctrl_start_dev(control.get(), static_cast<int>(::getpid())), "UBLK START_DEV");
    }
    const auto id = ublksrv_ctrl_get_dev_info(control.get())->dev_id;
    if (recoverable) {
        const auto& info = *ublksrv_ctrl_get_dev_info(control.get());
        record.volume_id = config.volume_id;
        record.boot_id = boot_id();
        record.device_id = id;
        record.server_pid = static_cast<int>(::getpid());
        record.pending_pid = 0;
        record.diskseq = disk_sequence(id);
        record.flags = info.flags;
        record.queues = info.nr_hw_queues;
        record.depth = info.queue_depth;
        record.max_io_bytes = info.max_io_buf_bytes;
        record.params = parameters(params);
        session.runtime = true;
        write_runtime(config, record);
    }
    std::cout << (recreated ? "fresh " : "") << "/dev/ublkb" << id << std::endl;

    while (!done) {
        const timespec timeout {0, 200 * 1000 * 1000};
        const int signal = ::sigtimedwait(&signals.set, nullptr, &timeout);
        if (signal == SIGINT || signal == SIGTERM) {
            if (detach_on_signal) {
                const std::lock_guard guard(context.io);
                engine.flush();
                // Closing io_uring/char FDs at process exit is the kernel's
                // detach protocol. RAII STOP/DEL would destroy recovery state.
                std::_Exit(0);
            }
            check_result(ublksrv_ctrl_stop_dev(control.get()), "UBLK STOP_DEV");
            break;
        }
        if (signal < 0 && errno != EAGAIN && errno != EINTR) fail_errno("sigtimedwait");
    }
    session.worker.join();
    engine.flush();
    if (queue_error < 0) check_result(queue_error, "ublk queue processing");
}

void start_ublk(Engine& engine, bool recoverable, bool detach_on_signal) {
    if (detach_on_signal && !recoverable)
        throw std::invalid_argument("detach requires a recoverable device");
    if (!recoverable && engine.config().format_version == 2 &&
        std::filesystem::exists(std::filesystem::symlink_status(runtime_path(engine.config()))))
        throw std::runtime_error("recovery runtime record already exists; recover or stop that device first");
    run_ublk(engine, recoverable, detach_on_signal, false);
}

void recover_ublk(Engine& engine, bool detach_on_signal, bool fail_io, bool restart_if_missing) {
    const bool restart = restart_if_missing && discard_stale_runtime(engine.config());
    run_ublk(engine, true, detach_on_signal, !restart, fail_io, restart);
}

void stop_waiting_ublk(Engine& engine) {
    if (discard_stale_runtime(engine.config())) return;
    const auto record = read_runtime(engine.config());
    auto control = control_device(record.device_id);
    validate_runtime(engine.config(), record, control);
    check_result(ublksrv_ctrl_stop_dev(control.get()), "UBLK STOP_DEV");
    check_result(ublksrv_ctrl_del_dev(control.get()), "UBLK DEL_DEV");
    remove_runtime(engine.config());
}

void stop_ublk(int device_id, int expected_pid) {
    auto control = control_device(device_id);
    check_result(ublksrv_ctrl_get_info(control.get()), "UBLK GET_INFO");
    if (expected_pid != 0 && ublksrv_ctrl_get_dev_info(control.get())->ublksrv_pid != expected_pid)
        throw std::runtime_error("refusing to stop a device owned by another process");
    std::unique_ptr<char, decltype(&std::free)> json(ublksrv_tgt_get_dev_data(control.get()), &std::free);
    ublksrv_tgt_base_json base {};
    if (!json || ublksrv_json_read_target_base_info(json.get(), &base) < 0 ||
        std::strcmp(base.name, target_name) != 0)
        throw std::runtime_error("refusing to stop a device without genblock runtime metadata");
    check_result(ublksrv_ctrl_stop_dev(control.get()), "UBLK STOP_DEV");
}

void cleanup_ublk(int device_id, int expected_pid) {
    auto control = control_device(device_id);
    const int result = ublksrv_ctrl_get_info(control.get());
    if (result == -ENOENT || result == -ENODEV) return;
    if (result < 0 && std::filesystem::is_directory("/sys/class/ublk-char") &&
        !std::filesystem::exists("/sys/class/ublk-char/ublkc" + std::to_string(device_id)))
        return;
    check_result(result, "UBLK GET_INFO");
    const auto* info = ublksrv_ctrl_get_dev_info(control.get());
    if (expected_pid <= 0 || info->ublksrv_pid != expected_pid || info->state == UBLK_S_DEV_LIVE)
        throw std::runtime_error("refusing to clean up a live or differently owned device");
    std::unique_ptr<char, decltype(&std::free)> json(ublksrv_tgt_get_dev_data(control.get()), &std::free);
    ublksrv_tgt_base_json base {};
    if (!json || ublksrv_json_read_target_base_info(json.get(), &base) < 0 ||
        std::strcmp(base.name, target_name) != 0)
        throw std::runtime_error("refusing to clean up a device without genblock runtime metadata");
    const int deleted = ublksrv_ctrl_del_dev(control.get());
    if (deleted != -ENOENT && deleted != -ENODEV) check_result(deleted, "UBLK DEL_DEV");
}

std::optional<bool> attached_ublk(const RecipeReader& definition) {
    bool unknown = false;
    try {
        for (const auto& entry : std::filesystem::directory_iterator("/sys/block")) {
            const auto name = entry.path().filename().string();
            if (!name.starts_with("ublkb")) continue;
            try {
                const auto id = parse_number(name.substr(5));
                if (id > static_cast<uint64_t>(std::numeric_limits<int>::max())) {
                    unknown = true;
                    continue;
                }
                if (::access("/dev/ublk-control", R_OK | W_OK) < 0) return {};
                auto control = control_device(static_cast<int>(id));
                const int result = ublksrv_ctrl_get_info(control.get());
                if (result == -ENOENT || result == -ENODEV) continue;
                check_result(result, "UBLK GET_INFO");
                const auto* info = ublksrv_ctrl_get_dev_info(control.get());
                if (info->state == UBLK_S_DEV_LIVE && definition.held_by(info->ublksrv_pid))
                    return true;
            } catch (const std::exception&) {
                // Permissions, hidden PIDs and disappearing devices are not proof of detachment.
                unknown = true;
            }
        }
    } catch (const std::exception&) {
        return {};
    }
    return unknown ? std::optional<bool>{} : std::optional<bool>{false};
}

} // namespace genblock
