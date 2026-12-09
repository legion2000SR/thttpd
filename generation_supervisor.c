/* Stable, privileged-enough master for complete thttpd configuration reloads.
 *
 * The master never parses HTTP, owns no client sockets and never enters the
 * document root or chroot. Every daemon generation starts from the executable
 * with a fresh configuration, binds its own listener set, then permanently
 * drops privileges. The previous generation drains only after a new worker
 * has initialized its event loop. Failed candidates leave service unchanged.
 */
#ifndef _GNU_SOURCE
#define _GNU_SOURCE 1
#endif
#include "generation_supervisor.h"
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <strings.h>
#include <poll.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <syslog.h>
#include <time.h>
#include <unistd.h>

#define MAX_DRAINING_GENERATIONS 8
#define RELOAD_READY_TIMEOUT_MS 10000
/* Prevent stalled old generations from exhausting the fixed drain slots.
 * Allow active requests to finish naturally before enforcing this bound. */
#define RELOAD_DRAIN_TIMEOUT_SECONDS 120

static volatile sig_atomic_t reload_requested;
static volatile sig_atomic_t exit_requested;
static volatile sig_atomic_t graceful_requested;
static volatile sig_atomic_t stats_requested;

static void master_signal(int signum)
{
    if (signum == SIGHUP) reload_requested = 1;
    else if (signum == SIGUSR2) stats_requested = 1;
    else {
        exit_requested = 1;
        graceful_requested = (signum == SIGUSR1);
    }
}

static void reset_handlers(void)
{
    signal(SIGHUP, SIG_DFL);
    signal(SIGTERM, SIG_DFL);
    signal(SIGINT, SIG_DFL);
    signal(SIGUSR1, SIG_DFL);
    signal(SIGUSR2, SIG_DFL);
    signal(SIGCHLD, SIG_DFL);
    signal(SIGALRM, SIG_DFL);
}

static int safe_pidfile(const char *path, int *fd_out, ino_t *inode_out)
{
    int fd;
    struct stat st;
    struct flock lock;
    char data[48];
    int n;
    if (!path || path[0] != '/') { errno = EINVAL; return -1; }
    fd = open(path, O_CREAT | O_RDWR | O_CLOEXEC | O_NOFOLLOW, 0600);
    if (fd < 0) return -1;
    if (fstat(fd, &st) || !S_ISREG(st.st_mode) ||
        st.st_nlink != 1 || st.st_uid != geteuid() ||
        (st.st_mode & 0022)) {
        errno = EPERM; goto fail;
    }
    memset(&lock, 0, sizeof(lock));
    lock.l_type = F_WRLCK;
    lock.l_whence = SEEK_SET;
    if (fcntl(fd, F_SETLK, &lock) < 0) goto fail;
    n = snprintf(data, sizeof(data), "%ld\n", (long)getpid());
    if (n <= 0 || n >= (int)sizeof(data) ||
        ftruncate(fd, 0) || pwrite(fd, data, (size_t)n, 0) != n)
        goto fail;
    *fd_out = fd;
    *inode_out = st.st_ino;
    return 0;
fail:
    {
        int saved = errno;
        close(fd);
        errno = saved;
        return -1;
    }
}

static void remove_owned_pidfile(const char *name, int fd, ino_t inode)
{
    struct stat st;
    if (fd >= 0 && name && lstat(name, &st) == 0 &&
        S_ISREG(st.st_mode) && st.st_ino == inode)
        (void)unlink(name);
    if (fd >= 0) close(fd);
}

/* Reloads can change the PID path. Read it from the new complete config
 * only after the replacement generation has started successfully. A CLI -i
 * override remains authoritative because the same command line is reused.
 */
static int candidate_pidfile(const char *config, const char *current,
                             int argc, char **argv,
                             char *result, size_t capacity)
{
    int i, fd, seen = 0;
    FILE *fp;
    struct stat st;
    char line[10000];
    for (i = 0; i < argc; ++i)
        if (strcmp(argv[i], "-i") == 0) {
            if (strlen(current) >= capacity) return -1;
            strcpy(result, current);
            return 0;
        }
    if (!config) return -1;
    fd = open(config, O_RDONLY | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK);
    if (fd < 0) return -1;
    if (fstat(fd, &st) || !S_ISREG(st.st_mode) ||
        st.st_size > 1048576 || (st.st_mode & 0022)) {
        close(fd);
        errno = EPERM;
        return -1;
    }
    fp = fdopen(fd, "r");
    if (!fp) { close(fd); return -1; }
    while (fgets(line, sizeof(line), fp)) {
        char *name = line, *value, *eq, *comment;
        size_t n = strlen(line);
        if (n && line[n - 1] != '\n' && !feof(fp)) goto invalid;
        comment = strchr(line, '#');
        if (comment) *comment = '\0';
        while (*name == ' ' || *name == '\t') ++name;
        eq = strchr(name, '=');
        if (!eq) continue;
        *eq = '\0';
        value = eq + 1;
        while (*value == ' ' || *value == '\t') ++value;
        n = strlen(value);
        while (n && (value[n - 1] == ' ' || value[n - 1] == '\t' ||
                      value[n - 1] == '\r' || value[n - 1] == '\n'))
            value[--n] = '\0';
        n = strlen(name);
        while (n && (name[n - 1] == ' ' || name[n - 1] == '\t'))
            name[--n] = '\0';
        if (strcasecmp(name, "pidfile") != 0) continue;
        if (seen++ || value[0] != '/' || strlen(value) >= capacity)
            goto invalid;
        strcpy(result, value);
    }
    if (ferror(fp)) goto invalid;
    fclose(fp);
    if (!seen) { errno = EINVAL; return -1; }
    return 0;
invalid:
    fclose(fp);
    errno = EINVAL;
    return -1;
}

static char **copy_argv(int argc, char **argv)
{
    char **copy;
    int i;
    copy = calloc((size_t)argc + 1, sizeof(*copy));
    if (!copy) return NULL;
    for (i = 0; i < argc; ++i) {
        copy[i] = strdup(argv[i]);
        if (!copy[i]) {
            while (i) free(copy[--i]);
            free(copy);
            return NULL;
        }
    }
    return copy;
}

static pid_t launch_generation(const char *binary, char **args)
{
    int pipefd[2], flags, ready = 0, status = 0;
    pid_t pid;
    char number[32];
    struct pollfd pollfd;
    struct timespec start, now;
    long elapsed;
    ssize_t n;

    if (pipe(pipefd) < 0) return -1;
    flags = fcntl(pipefd[0], F_GETFD, 0);
    if (flags >= 0) (void)fcntl(pipefd[0], F_SETFD, flags | FD_CLOEXEC);
    /* Write end deliberately survives exec to report event-loop readiness. */
    pid = fork();
    if (pid == 0) {
        close(pipefd[0]);
        reset_handlers();
        snprintf(number, sizeof(number), "%d", pipefd[1]);
        if (setenv("THTTPD_GENERATION_READY_FD", number, 1) < 0)
            _exit(127);
        execv(binary, args);
        _exit(127);
    }
    close(pipefd[1]);
    if (pid < 0) { close(pipefd[0]); return -1; }
    pollfd.fd = pipefd[0];
    pollfd.events = POLLIN | POLLHUP;
    (void)clock_gettime(CLOCK_MONOTONIC, &start);
    for (;;) {
        (void)clock_gettime(CLOCK_MONOTONIC, &now);
        elapsed = (now.tv_sec - start.tv_sec) * 1000L +
                  (now.tv_nsec - start.tv_nsec) / 1000000L;
        if (elapsed >= RELOAD_READY_TIMEOUT_MS) break;
        status = poll(&pollfd, 1, 100);
        if (status < 0 && errno == EINTR) continue;
        if (status < 0) break;
        if (status && (pollfd.revents & POLLIN)) {
            char marker;
            n = read(pipefd[0], &marker, 1);
            if (n == 1 && marker == 'R') { ready = 1; break; }
        }
        if (status && (pollfd.revents & (POLLHUP | POLLERR))) break;
        if (waitpid(pid, &status, WNOHANG) == pid) {
            pid = -1;
            break;
        }
    }
    close(pipefd[0]);
    if (ready) return pid;
    syslog(LOG_ERR, "candidate generation did not become ready; existing service retained");
    if (pid > 0) {
        (void)kill(pid, SIGTERM);
        (void)waitpid(pid, NULL, 0);
    }
    return -1;
}

/* Called in re-executed generations, before chroot/privilege changes.
 * The readiness channel is not a control socket and cannot execute commands.
 */
static int generation_ready_fd(void)
{
    char *s = getenv("THTTPD_GENERATION_READY_FD");
    char *end;
    long value;
    struct stat st;
    if (!s) return -1;
    errno = 0;
    value = strtol(s, &end, 10);
    if (errno || !*s || *end || value < 3 || value > INT_MAX ||
        fstat((int)value, &st) || !S_ISFIFO(st.st_mode)) {
        (void)unsetenv("THTTPD_GENERATION_READY_FD");
        return -1;
    }
    (void)unsetenv("THTTPD_GENERATION_READY_FD");
    return (int)value;
}

void generation_worker_ready(int fd)
{
    if (fd < 0) return;
    (void)write(fd, "R", 1);
    (void)close(fd);
}

void generation_worker_supervisor_close(int fd)
{
    if (fd >= 0) (void)close(fd);
}

int generation_master_start(int argc, char **argv, const char *binary,
                            const char *config, const char *pidfile, int debug)
{
    char **args;
    pid_t active, draining[MAX_DRAINING_GENERATIONS] = { 0 };
    time_t drain_started[MAX_DRAINING_GENERATIONS] = { 0 };
    int drain_terminated[MAX_DRAINING_GENERATIONS] = { 0 };
    int i, pidfd = -1;
    ino_t pid_inode = 0;
    char current_pidfile[PATH_MAX];
    struct timespec sleep_time = { 0, 100000000L };
    int generation_fd = generation_ready_fd();

    (void)config;
    if (generation_fd >= 0) return generation_fd;
    /* Without a PID file there is no discoverable 'thttpd -s reload'
     * target. Preserve old standalone startup for that configuration. */
    if (!pidfile || !*pidfile) return -1;
    if (strlen(pidfile) >= sizeof(current_pidfile)) {
        fprintf(stderr, "pidfile path too long\n");
        exit(1);
    }
    strcpy(current_pidfile, pidfile);
    args = copy_argv(argc, argv);
    if (!args) { perror("copy daemon argv"); exit(1); }
    if (!debug) {
#ifdef HAVE_DAEMON
        if (daemon(1, 0) < 0) { perror("daemon supervisor"); exit(1); }
#else
        pid_t child = fork();
        if (child < 0) { perror("fork supervisor"); exit(1); }
        if (child > 0) exit(0);
        if (setsid() < 0) { perror("setsid"); exit(1); }
#endif
    }
    if (safe_pidfile(current_pidfile, &pidfd, &pid_inode) < 0) {
        perror("thttpd supervisor pidfile");
        exit(1);
    }
    signal(SIGHUP, master_signal);
    signal(SIGTERM, master_signal);
    signal(SIGINT, master_signal);
    signal(SIGUSR1, master_signal);
    signal(SIGUSR2, master_signal);
    signal(SIGPIPE, SIG_IGN);

    active = launch_generation(binary, args);
    if (active < 0) {
        syslog(LOG_CRIT, "initial daemon generation failed");
        remove_owned_pidfile(current_pidfile, pidfd, pid_inode);
        exit(1);
    }
    (void)kill(active, SIGWINCH); /* Publish initial metrics socket. */
    syslog(LOG_NOTICE, "configuration master %ld: worker generation %ld ready",
           (long)getpid(), (long)active);
    while (active > 0) {
        int status;
        pid_t done;
        if (reload_requested && !exit_requested) {
            pid_t candidate;
            int slot = -1;
            reload_requested = 0;
            for (i = 0; i < MAX_DRAINING_GENERATIONS; ++i)
                if (!draining[i]) { slot = i; break; }
            if (slot == -1) {
                syslog(LOG_WARNING, "too many draining generations; reload refused");
            } else {
                candidate = launch_generation(binary, args);
                if (candidate > 0) {
                    char desired[PATH_MAX];
                    int new_pidfd = -1;
                    ino_t new_inode = 0;
                    if (candidate_pidfile(config, current_pidfile, argc, argv,
                                          desired, sizeof(desired)) < 0) {
                        syslog(LOG_ERR, "reload rejected: PID file configuration unavailable");
                        (void)kill(candidate, SIGTERM);
                        (void)waitpid(candidate, NULL, 0);
                    } else if (strcmp(desired, current_pidfile) != 0 &&
                               safe_pidfile(desired, &new_pidfd, &new_inode) < 0) {
                        syslog(LOG_ERR, "reload rejected: cannot acquire replacement PID file");
                        (void)kill(candidate, SIGTERM);
                        (void)waitpid(candidate, NULL, 0);
                    } else {
                        if (new_pidfd >= 0) {
                            remove_owned_pidfile(current_pidfile, pidfd, pid_inode);
                            pidfd = new_pidfd;
                            pid_inode = new_inode;
                            strcpy(current_pidfile, desired);
                        }
                        draining[slot] = active;
                        drain_started[slot] = time(NULL);
                        drain_terminated[slot] = 0;
                        active = candidate;
                        (void)kill(active, SIGWINCH); /* Publish metrics name. */
                        (void)kill(draining[slot], SIGUSR1);
                        syslog(LOG_NOTICE, "full configuration reload: generation %ld ready, old generation %ld draining",
                               (long)active, (long)draining[slot]);
                    }
                }
            }
        }
        if (stats_requested) {
            stats_requested = 0;
            (void)kill(active, SIGUSR2);
        }
        if (exit_requested) {
            int sig = graceful_requested ? SIGUSR1 : SIGTERM;
            (void)kill(active, sig);
            for (i = 0; i < MAX_DRAINING_GENERATIONS; ++i)
                if (draining[i]) (void)kill(draining[i], sig);
            break;
        }
        while ((done = waitpid(-1, &status, WNOHANG)) > 0) {
            if (done == active) {
                syslog(LOG_CRIT, "active worker generation %ld exited", (long)active);
                active = -1;
            }
            for (i = 0; i < MAX_DRAINING_GENERATIONS; ++i)
                if (draining[i] == done) {
                    draining[i] = 0;
                    drain_started[i] = 0;
                    drain_terminated[i] = 0;
                }
        }
        /* A long-lived connection or wedged CGI must not retain the old
         * worker generation indefinitely. Only the retired generation is
         * terminated; the newly serving generation is never signalled. */
        {
            time_t now = time(NULL);
            for (i = 0; i < MAX_DRAINING_GENERATIONS; ++i) {
                if (draining[i] > 0 && !drain_terminated[i] &&
                    drain_started[i] > 0 && now >= drain_started[i] &&
                    now - drain_started[i] >= RELOAD_DRAIN_TIMEOUT_SECONDS) {
                    syslog(LOG_WARNING,
                           "retired generation %ld exceeded %d-second drain limit; terminating",
                           (long)draining[i], RELOAD_DRAIN_TIMEOUT_SECONDS);
                    if (kill(draining[i], SIGTERM) == 0 || errno == ESRCH)
                        drain_terminated[i] = 1;
                }
            }
        }
        (void)nanosleep(&sleep_time, NULL);
    }
    if (active > 0) (void)waitpid(active, NULL, 0);
    for (i = 0; i < MAX_DRAINING_GENERATIONS; ++i)
        if (draining[i]) (void)waitpid(draining[i], NULL, 0);
    remove_owned_pidfile(current_pidfile, pidfd, pid_inode);
    exit(exit_requested ? 0 : 1);
}
