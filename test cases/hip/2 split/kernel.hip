#include <hip/hip_runtime.h>
#include <stdio.h>

__global__ void kernel (void) {}

int do_hip_stuff(void) {
    kernel<<<1,1>>>();

    printf("Hello, World!\n");
    return 0;
}
