/* Private metrics socket: no HTTP exposure, no network listener.
 * Each worker increments process-shared atomic counters; only the
 * unprivileged supervisor exposes snapshots to its own UID.
 */
#ifndef _GNU_SOURCE
#define _GNU_SOURCE 1
#endif
#include "admin_metrics.h"
#include <sys/types.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <sys/mman.h>
#include <sys/un.h>
#include <stddef.h>
#include <stdint.h>
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

struct admin_metrics {
    uint64_t accepted;
    uint64_t completed;
    uint64_t bytes_sent;
    uint64_t active;
    uint64_t peak_active;
    uint64_t active_workers[64];
};
static struct admin_metrics *shared_metrics;
static ino_t socket_inode;
static dev_t socket_device;

int admin_metrics_shared_init(void)
{
    shared_metrics = mmap(NULL, sizeof(*shared_metrics), PROT_READ | PROT_WRITE,
                          MAP_SHARED | MAP_ANONYMOUS, -1, 0);
    if (shared_metrics == MAP_FAILED) {
        shared_metrics = NULL;
        return -1;
    }
    memset(shared_metrics, 0, sizeof(*shared_metrics));
    return 0;
}

void admin_metrics_accepted(int worker_slot)
{
    uint64_t current, peak;
    if (!shared_metrics || worker_slot < 0 || worker_slot >= 64) return;
    __atomic_fetch_add(&shared_metrics->active_workers[worker_slot], 1, __ATOMIC_RELAXED);
    __atomic_fetch_add(&shared_metrics->accepted, 1, __ATOMIC_RELAXED);
    current = __atomic_add_fetch(&shared_metrics->active, 1, __ATOMIC_RELAXED);
    peak = __atomic_load_n(&shared_metrics->peak_active, __ATOMIC_RELAXED);
    while (current > peak &&
           !__atomic_compare_exchange_n(&shared_metrics->peak_active, &peak,
                                        current, 0, __ATOMIC_RELAXED,
                                        __ATOMIC_RELAXED)) {}
}

void admin_metrics_completed(long long sent, int worker_slot)
{
    if (!shared_metrics || worker_slot < 0 || worker_slot >= 64) return;
    __atomic_fetch_sub(&shared_metrics->active_workers[worker_slot], 1, __ATOMIC_RELAXED);
    __atomic_fetch_add(&shared_metrics->completed, 1, __ATOMIC_RELAXED);
    if (sent > 0)
        __atomic_fetch_add(&shared_metrics->bytes_sent, (uint64_t)sent,
                           __ATOMIC_RELAXED);
    __atomic_fetch_sub(&shared_metrics->active, 1, __ATOMIC_RELAXED);
}

/* A crashed worker may leave live counts behind.  Only the supervisor
 * calls reset after waitpid confirms that the worker has exited. */
void admin_metrics_reset_worker(int slot)
{
    uint64_t leaked;
    if (!shared_metrics || slot < 0 || slot >= 64) return;
    leaked = __atomic_exchange_n(&shared_metrics->active_workers[slot], 0,
                                 __ATOMIC_RELAXED);
    if (leaked)
        __atomic_fetch_sub(&shared_metrics->active, leaked, __ATOMIC_RELAXED);
}

/* An existing pathname is NEVER removed automatically: prevent taking over
 * an unrelated service socket or clobbering a symlink. */
int admin_metrics_listen(const char *path)
{
    struct sockaddr_un addr;
    struct stat st;
    char parent[sizeof(addr.sun_path)];
    char *slash;
    int fd, flags, bound;
    mode_t saved_umask;
    size_t len;
    if (!path || path[0] != '/' || (len = strlen(path)) >= sizeof(addr.sun_path)) {
        errno = EINVAL; return -1;
    }
    memcpy(parent, path, len + 1);
    slash = strrchr(parent, '/');
    if (!slash || !slash[1]) { errno = EINVAL; return -1; }
    if (slash == parent) parent[1] = '\0';
    else *slash = '\0';
    if (lstat(parent, &st) || !S_ISDIR(st.st_mode) ||
        (st.st_mode & 0022) || (st.st_uid != geteuid() && st.st_uid != 0)) {
        errno = EPERM; return -1;
    }
    if (lstat(path, &st) == 0) { errno = EEXIST; return -1; }
    if (errno != ENOENT) return -1;
    fd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd < 0) return -1;
    flags = fcntl(fd, F_GETFD, 0);
    if (flags >= 0) (void)fcntl(fd, F_SETFD, flags | FD_CLOEXEC);
    memset(&addr, 0, sizeof(addr));
    addr.sun_family = AF_UNIX;
    memcpy(addr.sun_path, path, len + 1);
    /* Never expose the socket through a permissive creation mask,
     * even briefly between bind() and chmod(). */
    saved_umask = umask(0077);
    bound = bind(fd, (struct sockaddr *)&addr,
                 (socklen_t)(offsetof(struct sockaddr_un, sun_path) + len + 1));
    umask(saved_umask);
    if (bound < 0)
        goto fail;
    if (chmod(path, 0600) != 0 || listen(fd, 16) != 0) {
        (void)unlink(path);
        goto fail;
    }
    if (lstat(path, &st) != 0 || !S_ISSOCK(st.st_mode)) {
        (void)unlink(path);
        goto fail;
    }
    socket_inode = st.st_ino;
    socket_device = st.st_dev;
    flags = fcntl(fd, F_GETFL, 0);
    if (flags >= 0) (void)fcntl(fd, F_SETFL, flags | O_NONBLOCK);
    return fd;
fail:
    {
        int saved = errno;
        close(fd);
        errno = saved;
    }
    return -1;
}

void admin_metrics_serve(int fd, unsigned workers, pid_t supervisor_pid)
{
    int client;
    char data[512];
    int n;
    struct ucred cred;
    socklen_t length = sizeof(cred);
    uint64_t accepted, completed, bytes, active, peak;
    if (!shared_metrics || fd < 0) return;
    client = accept(fd, NULL, NULL);
    if (client < 0) return;
    /* The socket is mode 0600; also verify kernel-supplied peer identity. */
    if (getsockopt(client, SOL_SOCKET, SO_PEERCRED, &cred, &length) < 0 ||
        length != sizeof(cred) || cred.uid != geteuid()) {
        close(client);
        return;
    }
    accepted = __atomic_load_n(&shared_metrics->accepted, __ATOMIC_RELAXED);
    completed = __atomic_load_n(&shared_metrics->completed, __ATOMIC_RELAXED);
    bytes = __atomic_load_n(&shared_metrics->bytes_sent, __ATOMIC_RELAXED);
    active = __atomic_load_n(&shared_metrics->active, __ATOMIC_RELAXED);
    peak = __atomic_load_n(&shared_metrics->peak_active, __ATOMIC_RELAXED);
    n = snprintf(data, sizeof(data),
                 "{\"event\":\"thttpd.metrics\",\"pid\":%ld,\"workers\":%u,"
                 "\"accepted_total\":%llu,\"completed_total\":%llu,"
                 "\"bytes_sent_total\":%llu,\"active\":%llu,\"peak_active\":%llu}\n",
                 (long)supervisor_pid, workers,
                 (unsigned long long)accepted, (unsigned long long)completed,
                 (unsigned long long)bytes, (unsigned long long)active,
                 (unsigned long long)peak);
    if (n > 0 && n < (int)sizeof(data)) {
#ifdef MSG_NOSIGNAL
        (void)send(client, data, (size_t)n, MSG_DONTWAIT | MSG_NOSIGNAL);
#else
        (void)send(client, data, (size_t)n, MSG_DONTWAIT);
#endif
    }
    close(client);
}

void admin_metrics_cleanup(int fd, const char *path)
{
    struct stat st;
    if (fd < 0) return;
    if (path && lstat(path, &st) == 0 &&
        S_ISSOCK(st.st_mode) && st.st_ino == socket_inode &&
        st.st_dev == socket_device)
        (void)unlink(path);
    (void)close(fd);
}
