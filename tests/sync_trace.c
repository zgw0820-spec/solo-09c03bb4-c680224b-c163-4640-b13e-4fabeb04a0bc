/* LD_PRELOAD 拦截器：统计进程内 libc fsync/fdatasync 调用，并打印目标文件。
 * 用于在 syscall 边界核对"每条录入最多一次持久化同步"。
 * 编译: gcc -shared -fPIC -o /tmp/sync_trace.so tests/sync_trace.c -ldl
 */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <stdio.h>
#include <string.h>
#include <unistd.h>

static int (*real_fsync)(int) = NULL;
static int (*real_fdatasync)(int) = NULL;
static long fsync_count = 0;
static long fdatasync_count = 0;

static void log_target(int fd, const char *op) {
    char link[64];
    char path[512];
    snprintf(link, sizeof(link), "/proc/self/fd/%d", fd);
    ssize_t n = readlink(link, path, sizeof(path) - 1);
    if (n >= 0) {
        path[n] = '\0';
        fprintf(stderr, "[sync_trace] %s(fd=%d) -> %s\n", op, fd, path);
    } else {
        fprintf(stderr, "[sync_trace] %s(fd=%d) -> ?\n", op, fd);
    }
}

int fsync(int fd) {
    if (!real_fsync) real_fsync = dlsym(RTLD_NEXT, "fsync");
    fsync_count++;
    log_target(fd, "fsync");
    return real_fsync(fd);
}

int fdatasync(int fd) {
    if (!real_fdatasync) real_fdatasync = dlsym(RTLD_NEXT, "fdatasync");
    fdatasync_count++;
    log_target(fd, "fdatasync");
    return real_fdatasync(fd);
}

__attribute__((destructor)) static void report_total(void) {
    fprintf(stderr, "[sync_trace] PROCESS_TOTAL_FSYNC=%ld FDATASYNC=%ld\n",
            fsync_count, fdatasync_count);
}
