#define _GNU_SOURCE
#include <dlfcn.h>
#include <stdarg.h>
#include <stdint.h>
#include <string.h>
#include <time.h>
#include <stdio.h>
#include <wayland-client-core.h>
#include <wayland-util.h>

typedef struct wl_proxy *(*array_flags_fn)(struct wl_proxy *, uint32_t,
                                           const struct wl_interface *, uint32_t,
                                           uint32_t, const union wl_argument *);

static struct wl_proxy *shell_proxy;
static uint32_t shell_version;
static uintptr_t shell_output;
static double captured_at;
static int resent;

static double now_s(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return ts.tv_sec + ts.tv_nsec / 1e9;
}

static array_flags_fn get_array_flags(void) {
    static array_flags_fn real;
    if (!real) real = (array_flags_fn)dlsym(RTLD_NEXT, "wl_proxy_marshal_array_flags");
    return real;
}

static int arg_count(const char *cls, uint32_t opcode) {
    if (!cls) return -1;
    if (strcmp(cls, "wl_display") == 0) {
        if (opcode == 0 || opcode == 1) return 1;
    } else if (strcmp(cls, "wl_registry") == 0) {
        if (opcode == 0) return 4;
    } else if (strcmp(cls, "wl_compositor") == 0) {
        if (opcode == 0 || opcode == 1) return 1;
    } else if (strcmp(cls, "wl_surface") == 0) {
        switch (opcode) {
        case 0: case 6: return 0;
        case 1: return 3;
        case 2: case 9: return 4;
        case 3: case 4: case 5: case 7: case 8: return 1;
        case 10: return 2;
        }
    } else if (strcmp(cls, "wl_buffer") == 0) {
        if (opcode == 0) return 0;
    } else if (strcmp(cls, "wl_shell") == 0) {
        if (opcode == 0) return 2;
    } else if (strcmp(cls, "wl_shell_surface") == 0) {
        switch (opcode) {
        case 0: case 7: return 1;
        case 1: return 2;
        case 2: return 3;
        case 3: return 0;
        case 4: return 4;
        case 5: return 3;
        case 6: return 6;
        case 8: case 9: return 1;
        }
    } else if (strcmp(cls, "wl_seat") == 0) {
        if (opcode <= 2) return 1;
        if (opcode == 3) return 0;
    } else if (strcmp(cls, "wl_pointer") == 0) {
        if (opcode == 0) return 4;
        if (opcode == 1) return 0;
    } else if (strcmp(cls, "wl_keyboard") == 0 || strcmp(cls, "wl_touch") == 0
               || strcmp(cls, "wl_output") == 0) {
        if (opcode == 0) return 0;
    } else if (strcmp(cls, "android_wlegl") == 0) {
        if (opcode == 0) return 3;
        if (opcode == 1 || opcode == 2) return 5;
    } else if (strcmp(cls, "android_wlegl_handle") == 0) {
        if (opcode == 0) return 1;
        if (opcode == 1) return 0;
    }
    return -1;
}

static void resend_fullscreen(void) {
    array_flags_fn real = get_array_flags();
    if (!real) return;
    resent = 1;
    union wl_argument args[3];
    memset(args, 0, sizeof(args));
    args[2].o = (struct wl_object *)shell_output;
    fprintf(stderr, "FSHIM resend fullscreen proxy=%p\n", (void *)shell_proxy);
    real(shell_proxy, 5, NULL, shell_version, 0, args);
}

struct wl_proxy *wl_proxy_marshal_flags(struct wl_proxy *proxy, uint32_t opcode,
                                         const struct wl_interface *interface,
                                         uint32_t version, uint32_t flags, ...) {
    array_flags_fn real = get_array_flags();
    const char *cls = proxy ? wl_proxy_get_class(proxy) : NULL;
    int count = arg_count(cls, opcode);
    union wl_argument args[12];
    memset(args, 0, sizeof(args));

    if (count < 0) {
        fprintf(stderr, "FSHIM unknown request class=%s opcode=%u\n",
                cls ? cls : "(null)", opcode);
        count = 0;
    }

    va_list ap;
    va_start(ap, flags);
    for (int i = 0; i < count; i++)
        args[i].o = (struct wl_object *)va_arg(ap, uintptr_t);
    va_end(ap);

    if (cls && strcmp(cls, "wl_shell_surface") == 0 && opcode == 5 &&
        interface == NULL && flags == 0 && !shell_proxy) {
        fprintf(stderr, "FSHIM capture opcode5 proxy=%p ver=%u a3=%p\n",
                (void *)proxy, version, (void *)args[2].o);
        shell_proxy = proxy;
        shell_version = version;
        shell_output = (uintptr_t)args[2].o;
        captured_at = now_s();
    }

    if (shell_proxy && !resent && now_s() - captured_at > 1.5)
        resend_fullscreen();

    if (!real) return NULL;
    return real(proxy, opcode, interface, version, flags, args);
}
