#include "genblock/ublk.hpp"
#include "genblock/request.hpp"

#include <ublksrv.h>
#include <ublksrv_utils.h>

#include <atomic>
#include <bit>
#include <csignal>
#include <cstdlib>
#include <cstring>
#include <future>
#include <iostream>
#include <memory>
#include <limits>
#include <pthread.h>
#include <thread>

namespace genblock {
namespace {

constexpr unsigned io_buffer_bytes = 512 * 1024;
constexpr const char* target_name = "genblock";

void check_result(int result, const char* operation) {
    if (result < 0) throw std::system_error(-result, std::generic_category(), operation);
}

int init_target(ublksrv_dev* dev, int type, int, char**) {
    const auto* ctrl = ublksrv_get_ctrl_dev(dev);
    auto* engine = static_cast<Engine*>(ublksrv_ctrl_get_priv_data(ctrl));
    dev->tgt.dev_size = engine->config().capacity();
    dev->tgt.tgt_ring_depth = ublksrv_ctrl_get_dev_info(ctrl)->queue_depth;
    dev->tgt.tgt_data = engine;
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
        auto& engine = *static_cast<Engine*>(queue->dev->tgt.tgt_data);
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
    return target;
}

const ublksrv_tgt_type target = make_target();

struct ControlDeleter {
    void operator()(ublksrv_ctrl_dev* dev) const { ublksrv_ctrl_deinit(dev); }
};
using Control = std::unique_ptr<ublksrv_ctrl_dev, ControlDeleter>;

Control control_device(int id) {
    ublksrv_dev_data data {};
    data.dev_id = id;
    data.max_io_buf_bytes = io_buffer_bytes;
    data.nr_hw_queues = 1;
    data.queue_depth = 16;
    data.tgt_type = target_name;
    data.tgt_ops = &target;
    data.run_dir = ublksrv_get_pid_dir();
    Control control(ublksrv_ctrl_init(&data));
    if (!control)
        throw std::runtime_error("cannot initialize ublk control; need /dev/ublk-control, "
                                 "io_uring support, and permission (normally root)");
    return control;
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

// Destruction covers errors between ADD, queue initialization and START.
// Deleting a never-started device aborts FETCH requests before joining.
class Session {
public:
    explicit Session(Control& control) : control_(control) {}
    ~Session() {
        if (started) {
            const int result = ublksrv_ctrl_stop_dev(control_.get());
            if (result < 0) std::cerr << "warning: stop failed: " << result << '\n';
        }
        if (added && !started) {
            ublksrv_ctrl_del_dev(control_.get());
            added = false;
        }
        if (worker.joinable()) worker.join();
        if (dev) ublksrv_dev_deinit(dev);
        if (added) {
            const int result = ublksrv_ctrl_del_dev(control_.get());
            if (result < 0) std::cerr << "warning: delete failed: " << result << '\n';
        }
    }
    const ublksrv_dev* dev = nullptr;
    std::thread worker;
    bool added = false;
    bool started = false;
private:
    Control& control_;
};

} // namespace

void start_ublk(Engine& engine) {
    SignalMask signals;
    auto control = control_device(-1);
    // These must outlive Session: its error-path destructor joins a worker
    // that still references them.
    std::promise<int> ready;
    auto initialized = ready.get_future();
    std::atomic<bool> done = false;
    std::atomic<int> queue_error = 0;
    Session session(control);
    ublksrv_ctrl_set_priv_data(control.get(), &engine);
    check_result(ublksrv_ctrl_add_dev(control.get()), "UBLK ADD_DEV");
    session.added = true;
    check_result(ublksrv_ctrl_get_affinity(control.get()), "UBLK GET_AFFINITY");
    std::filesystem::create_directories(ublksrv_get_pid_dir());
    session.dev = ublksrv_dev_init(control.get());
    if (!session.dev) throw std::runtime_error("ublksrv_dev_init failed");

    ublk_params params {};
    params.types = UBLK_PARAM_TYPE_BASIC | UBLK_PARAM_TYPE_DISCARD;
    params.basic.attrs = UBLK_ATTR_VOLATILE_CACHE | UBLK_ATTR_FUA;
    const auto shift = static_cast<__u8>(std::countr_zero(engine.config().block_size));
    params.basic.logical_bs_shift = shift;
    params.basic.physical_bs_shift = shift;
    params.basic.io_min_shift = shift;
    params.basic.io_opt_shift = shift;
    params.basic.max_sectors = io_buffer_bytes / 512;
    params.basic.dev_sectors = engine.config().capacity() / 512;
    params.discard.discard_granularity = engine.config().block_size;
    params.discard.max_discard_sectors = (1U << 21); // 1 GiB; no data buffer needed
    params.discard.max_write_zeroes_sectors = (1U << 21);
    params.discard.max_discard_segments = 1;
    check_result(ublk_json_write_params(control.get(), &params), "store parameters");
    check_result(ublksrv_ctrl_set_params(control.get(), &params), "UBLK SET_PARAMS");

    session.worker = std::thread([&] {
        const auto* queue = ublksrv_queue_init(session.dev, 0, nullptr);
        if (!queue) {
            ready.set_value(-EIO);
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
    check_result(ublksrv_ctrl_start_dev(control.get(), static_cast<int>(::getpid())), "UBLK START_DEV");
    session.started = true;
    const auto id = ublksrv_ctrl_get_dev_info(control.get())->dev_id;
    std::cout << "/dev/ublkb" << id << std::endl;

    while (!done) {
        const timespec timeout {0, 200 * 1000 * 1000};
        const int signal = ::sigtimedwait(&signals.set, nullptr, &timeout);
        if (signal == SIGINT || signal == SIGTERM) {
            check_result(ublksrv_ctrl_stop_dev(control.get()), "UBLK STOP_DEV");
            session.started = false;
            break;
        }
        if (signal < 0 && errno != EAGAIN && errno != EINTR) fail_errno("sigtimedwait");
    }
    session.worker.join();
    engine.flush();
    if (queue_error < 0) check_result(queue_error, "ublk queue processing");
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
