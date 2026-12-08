#include <ublksrv.h>
#include <iostream>
#include <memory>
#include <stdexcept>
#include <string>

int main(int argc, char** argv) {
    try {
        if (argc != 2 && argc != 6)
            throw std::runtime_error("ID [expected-state expected-pid expected-flags expected-sectors]");
        const auto id = std::stoi(argv[1]);
        ublksrv_dev_data data {};
        data.dev_id = id;
        data.run_dir = ublksrv_get_pid_dir();
        std::unique_ptr<ublksrv_ctrl_dev, decltype(&ublksrv_ctrl_deinit)>
            ctrl(ublksrv_ctrl_init(&data), &ublksrv_ctrl_deinit);
        if (!ctrl || ublksrv_ctrl_get_info(ctrl.get()) < 0)
            throw std::runtime_error("GET_INFO failed");
        const auto info = *ublksrv_ctrl_get_dev_info(ctrl.get());
        ublk_params p {};
        p.len = sizeof(p);
        if (ublksrv_ctrl_get_params(ctrl.get(), &p) < 0 || !(p.types & UBLK_PARAM_TYPE_BASIC))
            throw std::runtime_error("GET_PARAMS failed");
        std::cout << "{\"id\":" << info.dev_id << ",\"state\":" << info.state
                  << ",\"pid\":" << info.ublksrv_pid << ",\"flags\":" << info.flags
                  << ",\"sectors\":" << p.basic.dev_sectors << "}\n";
        if (argc == 6) {
            if (info.state != UBLK_S_DEV_DEAD || info.state != std::stoul(argv[2]) ||
                info.ublksrv_pid != std::stoi(argv[3]) || info.flags != std::stoull(argv[4]) ||
                p.basic.dev_sectors != std::stoull(argv[5]))
                throw std::runtime_error("refusing deletion: exact inactive snapshot mismatch");
            if (ublksrv_ctrl_del_dev(ctrl.get()) < 0) throw std::runtime_error("DEL_DEV failed");
        }
    } catch (const std::exception& e) {
        std::cerr << e.what() << '\n';
        return 1;
    }
}
