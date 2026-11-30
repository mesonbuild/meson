#include <zlib.h>

int helper_fn(void)
{
    return zlibVersion()[0] != '\0';
}
