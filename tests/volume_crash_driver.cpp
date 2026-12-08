#include "genblock/volume.hpp"

#include <iostream>
#include <stdexcept>
#include <unistd.h>

int main(int argc, char** argv) {
    try {
        if (argc != 4) throw std::invalid_argument("expected operation, directory, checkpoint");
        const genblock::VolumeCheckpoint crash = [&](std::string_view point) {
            if (point == argv[3]) ::_exit(86);
        };
        if (std::string_view(argv[1]) == "create")
            genblock::create_volume(argv[2], 1048576, 4096, 42, {}, crash);
        else if (std::string_view(argv[1]) == "delete")
            genblock::delete_volume(argv[2], crash);
        else throw std::invalid_argument("unknown crash operation");
        std::cerr << "checkpoint was not reached\n";
        return 2;
    } catch (const std::exception& error) {
        std::cerr << error.what() << '\n';
        return 1;
    }
}
