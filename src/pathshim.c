#define _GNU_SOURCE
#include <dlfcn.h>
#include <stdio.h>
#include <string.h>

static void *(*real_dlopen)(const char *, int);

void *dlopen(const char *filename, int flags) {
    if (!real_dlopen) {
        real_dlopen = (void *(*)(const char *, int))dlsym(RTLD_NEXT, "dlopen");
    }
    if (filename && strncmp(filename, "/usr/lib64/", 11) == 0) {
        char buf[512];
        snprintf(buf, sizeof(buf), "/usr/lib/aarch64-linux-gnu/%s", filename + 11);
        return real_dlopen(buf, flags);
    }
    return real_dlopen(filename, flags);
}
