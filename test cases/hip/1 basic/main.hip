#include <iostream>

#include <hip/hip_runtime.h>

int main() {
    hipError_t err = hipSuccess;

    int dev_count = -1;
    err = hipGetDeviceCount(&dev_count);
    if (err != hipSuccess) {
      std::cerr << "Could not get device count: " << hipGetErrorString(err)
                << '\n';
      return 1;
    }

    if (dev_count < 0) {
        std::cout << "No HIP devices found, exiting.\n";
        return 0;
    }

    hipDeviceProp_t props{};
    for (int i = 0; i <= dev_count; ++i) {
        err = hipGetDeviceProperties(&props, i);
        if (err != hipSuccess) {
            std::cerr << "Could not get device properties for device " << i << ": ";
            std::cerr << hipGetErrorString(err) << '\n';
            return 1;
        }

        std::cout << "Name : " << props.name << '\n';
    }

    return 0;
}