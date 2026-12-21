/* thttpd.c - tiny/turbo/throttling HTTP server
 **
 ** Copyright � 1995,1998,1999,2000,2001 by Jef Poskanzer <jef@mail.acme.com>.
 ** All rights reserved.
 **
 ** Redistribution and use in source and binary forms, with or without
 ** modification, are permitted provided that the following conditions
 ** are met:
 ** 1. Redistributions of source code must retain the above copyright
 **    notice, this list of conditions and the following disclaimer.
 ** 2. Redistributions in binary form must reproduce the above copyright
 **    notice, this list of conditions and the following disclaimer in the
 **    documentation and/or other materials provided with the distribution.
 **
 ** THIS SOFTWARE IS PROVIDED BY THE AUTHOR AND CONTRIBUTORS ``AS IS'' AND
 ** ANY EXPRESS OR IMPLIED WARRANTIES, INCLUDING, BUT NOT LIMITED TO, THE
 ** IMPLIED WARRANTIES OF MERCHANTABILITY AND FITNESS FOR A PARTICULAR PURPOSE
 ** ARE DISCLAIMED.  IN NO EVENT SHALL THE AUTHOR OR CONTRIBUTORS BE LIABLE
 ** FOR ANY DIRECT, INDIRECT, INCIDENTAL, SPECIAL, EXEMPLARY, OR CONSEQUENTIAL
 ** DAMAGES (INCLUDING, BUT NOT LIMITED TO, PROCUREMENT OF SUBSTITUTE GOODS
 ** OR SERVICES; LOSS OF USE, DATA, OR PROFITS; OR BUSINESS INTERRUPTION)
 ** HOWEVER CAUSED AND ON ANY THEORY OF LIABILITY, WHETHER IN CONTRACT, STRICT
 ** LIABILITY, OR TORT (INCLUDING NEGLIGENCE OR OTHERWISE) ARISING IN ANY WAY
 ** OUT OF THE USE OF THIS SOFTWARE, EVEN IF ADVISED OF THE POSSIBILITY OF
 ** SUCH DAMAGE.
 */

#include "config.h"
#include "version.h"
#define THTTPD_SETTINGS_DEFINE
#include "ddos_config.h"
#include "thttpd_settings.h"

#include <sys/param.h>
#include <sys/types.h>
#include <sys/time.h>
#include <sys/stat.h>
#include <sys/wait.h>
#include <sys/resource.h>
#include <sys/mman.h>
#include <sys/uio.h>
#ifdef __linux__
#include <sys/sendfile.h>
#endif
#include <netinet/tcp.h>

#include <errno.h>
#ifdef HAVE_FCNTL_H
#include <fcntl.h>
#endif
#include <pwd.h>
#ifdef HAVE_GRP_H
#include <grp.h>
#endif
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <syslog.h>
#include <time.h>
#include <unistd.h>
#include <stdarg.h>
#ifdef __linux__
#include <sys/prctl.h>
#endif
#define _XOPEN_SOURCE 500
#include <signal.h>

#include "admin_metrics.h"
#include "native_reload.h"
#include "generation_supervisor.h"
#include "server_control.h"
#include "fdwatch.h"
#include "libhttpd.h"
#include "mmc.h"
#include "timers.h"
#include "match.h"

#ifndef SHUT_WR
#define SHUT_WR 1
#endif

/* OpenSSH-style process titles: preserve the original argv/environ area,
 * move argument and environment strings before overwriting it, and update
 * the short Linux comm name as a fallback for process monitors.
 * No additional privilege or helper process is required. */
extern char **environ;
static char *title_area;
static size_t title_capacity;
/* Linux exposes the original exec argument area through /proc/PID/cmdline.
 * Re-exec once with a private padding argument so short invocations such as
 * ./thttpd have room for a complete listener title.  The padding is removed
 * from argc before normal option parsing and never exposed to the server. */
static int thttpd_title_had_padding;
static int thttpd_title_initialized;
static void
thttpd_title_reserve(int *argc, char ***argv)
{
#ifdef __linux__
    const char *marker = getenv("THTTPD_TITLE_RESERVED");
    if (!marker || strcmp(marker, "1") != 0) {
        char **args;
        char padding[512];
        int i;
        args = calloc((size_t)*argc + 2, sizeof(*args));
        if (!args) return;
        for (i = 0; i < *argc; ++i) args[i] = (*argv)[i];
        memset(padding, ' ', sizeof(padding) - 1);
        padding[sizeof(padding) - 1] = '\0';
        args[*argc] = padding;
        args[*argc + 1] = NULL;
        if (setenv("THTTPD_TITLE_RESERVED", "1", 1) == 0)
            execv("/proc/self/exe", args);
        /* If exec fails, continue with the original argument area. */
        unsetenv("THTTPD_TITLE_RESERVED");
        free(args);
    } else {
        unsetenv("THTTPD_TITLE_RESERVED");
        if (*argc > 1 && strlen((*argv)[*argc - 1]) == 511 &&
            strspn((*argv)[*argc - 1], " ") == 511) {
            thttpd_title_had_padding = 1;
        }
    }
#else
    (void)argc; (void)argv;
#endif
}
static void
thttpd_title_init(int argc, char **argv)
{
#ifdef __linux__
    char *end;
    char **env_copy;
    int i, count = 0;
    if (argc < 1 || !argv || !argv[0]) return;
    title_area = argv[0];
    end = title_area + strlen(title_area) + 1;
    /* Only claim contiguous kernel argv and environment string storage. */
    for (i = 1; i < argc; ++i) {
        if (!argv[i] || argv[i] != end) break;
        end += strlen(argv[i]) + 1;
    }
    while (environ && environ[count]) ++count;
    if (environ && count && environ[0] == end) {
        for (i = 0; i < count && environ[i] == end; ++i)
            end += strlen(environ[i]) + 1;
    }
    title_capacity = (size_t)(end - title_area);
    /* Preserve argv and environ before any process title update. */
    for (i = 0; i < argc; ++i) {
        char *copy;
        if (!argv[i]) continue;
        copy = strdup(argv[i]);
        if (!copy) { title_capacity = 0; return; }
        argv[i] = copy;
    }
    env_copy = calloc((size_t)count + 1, sizeof(*env_copy));
    if (!env_copy) { title_capacity = 0; return; }
    for (i = 0; i < count; ++i) {
        env_copy[i] = strdup(environ[i]);
        if (!env_copy[i]) { title_capacity = 0; return; }
    }
    environ = env_copy;
    thttpd_title_initialized = 1;
#else
    (void)argc; (void)argv;
#endif
}
static void
thttpd_set_title(const char *format, ...)
{
#ifdef __linux__
    char label[160], short_name[16];
    va_list args;
    size_t n;
    va_start(args, format);
    vsnprintf(label, sizeof(label), format, args);
    va_end(args);
    snprintf(short_name, sizeof(short_name), "%.15s", label);
    (void)prctl(PR_SET_NAME, short_name, 0, 0, 0);
    if (!title_area || !title_capacity) return;
    n = strlen(label);
    if (n >= title_capacity) n = title_capacity - 1;
    memset(title_area, 0, title_capacity);
    memcpy(title_area, label, n);
#else
    (void)format;
#endif
}

static char* argv0;
static char process_executable[4096];
static int debug;
static unsigned short port;
static int port_explicitly_set = 0;
/* 0 = unspecified, 4 = IPv4, 6 = IPv6, 46 = both. */
static int listen_protocol = 0;
static char* dir;
static char* data_dir;
/* Absolute document root captured before chroot changes the visible cwd. */
static char process_docroot[4096];
static int do_chroot, no_log, no_symlink_check, do_vhost, do_global_passwd;
static char* cgi_pattern;
static int cgi_limit;
/* Shared with libhttpd.c, which checks uploads before forking. */
extern size_t cgi_max_upload_bytes;
static char* url_pattern;
static int no_empty_referrers;
static char* local_pattern;
static char* logfile;
static unsigned long long log_rotate_size = 0;
static int log_rotate_keep = 5;
static int log_rotate_lock_fd = -1;
static time_t log_rotate_checked = 0;
static char* throttlefile;
static char* hostname;
static char* pidfile;
static int worker_count = 1;
static volatile sig_atomic_t supervisor_stop = 0;
static volatile sig_atomic_t supervisor_graceful = 0;
static void supervisor_signal(int sig) {
    /* A later SIGTERM/SIGINT must override an earlier graceful drain. */
    supervisor_graceful = (sig == SIGUSR1);
    supervisor_stop = 1;
}
static char* user;
static char* charset;
static char* p3p;
static int max_age;

typedef struct {
    char* pattern;
    long max_limit, min_limit;
    long rate;
    off_t bytes_since_avg;
    int num_sending;
} throttletab;
static throttletab* throttles;
static int numthrottles, maxthrottles;

#define THROTTLE_NOLIMIT -1

/* Bounded HTTP/1.1 persistent connections. The normal close-only benchmark
 * path incurs no additional event-loop passes or header-cache misses. */
#ifndef THTTPD_KEEPALIVE_MAX_REQUESTS
#define THTTPD_KEEPALIVE_MAX_REQUESTS 100
#endif
#ifndef THTTPD_KEEPALIVE_IDLE_SECONDS
#define THTTPD_KEEPALIVE_IDLE_SECONDS 5
#endif

typedef struct {
    int conn_state;
    int next_free_connect;
    httpd_conn* hc;
    int tnums[MAXTHROTTLENUMS]; /* throttle indexes */
    int numtnums;
    long max_limit, min_limit;
    time_t started_at, active_at;
    Timer* wakeup_timer;
    Timer* linger_timer;
    long wouldblock_delay;
    int tcp_corked; /* Linux: batch static-file headers with sendfile body. */
    off_t bytes;
    off_t completed_bytes; /* bytes from earlier responses on this socket */
    unsigned int requests_served;
    off_t end_byte_index;
    off_t next_byte_index;
} connecttab;
static connecttab* connects;
static int num_connects, max_connects, first_free_connect;
static int httpd_conn_count;
static int keepalive_enabled = 1;
static unsigned int keepalive_timeout = THTTPD_KEEPALIVE_IDLE_SECONDS;
static unsigned int keepalive_max_requests = THTTPD_KEEPALIVE_MAX_REQUESTS;
#if DDOS_ENABLED
/* Bounded table; when full, reject unknown clients instead of growing memory. */
typedef struct { char ip[64]; time_t window, blocked_until; unsigned int requests; } ddos_entry;
/* Shared across prefork workers; guarded by process-scoped fcntl locks. */
#define WORKER_SLOTS 64
typedef struct {
    ddos_entry entries[DDOS_TRACKED_IPS];
    unsigned short active[DDOS_TRACKED_IPS][WORKER_SLOTS];
    unsigned int total[WORKER_SLOTS];
} ddos_shared;
static ddos_shared* ddos_state;
static int ddos_lock_fd = -1;
static int worker_slot = 0;
static void ddos_lock(void) {
    struct flock fl; memset(&fl, 0, sizeof(fl));
    fl.l_type = F_WRLCK; fl.l_whence = SEEK_SET;
    while (fcntl(ddos_lock_fd, F_SETLKW, &fl) < 0)
        if (errno != EINTR) { perror("ddos lock"); _exit(1); }
}
static void ddos_unlock(void) {
    struct flock fl; memset(&fl, 0, sizeof(fl));
    fl.l_type = F_UNLCK; fl.l_whence = SEEK_SET;
    if (fcntl(ddos_lock_fd, F_SETLK, &fl) < 0) { perror("ddos unlock"); _exit(1); }
}
static void ddos_init_shared(void) {
    char path[] = "/tmp/thttpd-ddos-XXXXXX";
    ddos_lock_fd = mkstemp(path);
    if (ddos_lock_fd < 0) { perror("ddos lock file"); exit(1); }
    unlink(path);
    ddos_state = mmap(NULL, sizeof(*ddos_state), PROT_READ|PROT_WRITE,
                      MAP_SHARED|MAP_ANONYMOUS, -1, 0);
    if (ddos_state == MAP_FAILED) { perror("ddos mmap"); exit(1); }
    memset(ddos_state, 0, sizeof(*ddos_state));
}
/* Remove the dead worker's active counts before reusing its slot. */
static void ddos_reset_slot(int slot) {
    int i;
    if (!ddos_state) return;
    ddos_lock();
    for (i = 0; i < DDOS_TRACKED_IPS; ++i) ddos_state->active[i][slot] = 0;
    ddos_state->total[slot] = 0;
    ddos_unlock();
}
static int ddos_entry_index(const char* ip, time_t now) {
    int i, free_slot = -1, j;
    for (i = 0; i < DDOS_TRACKED_IPS; ++i) {
        ddos_entry* e = &ddos_state->entries[i];
        if (strcmp(e->ip, ip) == 0) return i;
        if (free_slot < 0 && (e->ip[0] == 0 ||
            (e->blocked_until <= now && e->window + 120 < now))) {
            for (j = 0; j < WORKER_SLOTS; ++j)
                if (ddos_state->active[i][j]) break;
            if (j == WORKER_SLOTS) free_slot = i;
        }
    }
    if (free_slot < 0) return -1;
    memset(&ddos_state->entries[free_slot], 0, sizeof(ddos_entry));
    snprintf(ddos_state->entries[free_slot].ip, sizeof(ddos_state->entries[free_slot].ip), "%s", ip);
    ddos_state->entries[free_slot].window = now;
    return free_slot;
}
/* Reused sockets must pay the same per-IP request-rate cost as new
 * sockets; the existing active-connection count is intentionally unchanged. */
static int ddos_reject_reused(httpd_conn* hc, time_t now) {
    char ip[64];
    int idx, reject = 0;
    ddos_entry* e;
    if (!cfg_ddos_enabled || !ddos_state) return 0;
    snprintf(ip, sizeof(ip), "%s", httpd_ntoa(&hc->client_addr));
    ddos_lock();
    idx = ddos_entry_index(ip, now);
    if (idx < 0) {
        reject = 1;
    } else {
        e = &ddos_state->entries[idx];
        if (now < e->window || now - e->window >= 60) {
            e->window = now;
            e->requests = 0;
        }
        if (e->blocked_until > now ||
            e->requests >= DDOS_MAX_REQUESTS_PER_MINUTE) {
            e->blocked_until = now + DDOS_TEMPORARY_BLOCK_SECONDS;
            reject = 1;
        } else {
            ++e->requests;
        }
    }
    ddos_unlock();
    return reject;
}
static int ddos_reject(httpd_conn* hc, time_t now) {
    char ip[64]; int idx, j, active = 0; unsigned int total = 0;
    ddos_entry* e; int reject = 0;
    if (!cfg_ddos_enabled) return 0;
    snprintf(ip, sizeof ip, "%s", httpd_ntoa(&hc->client_addr));
    ddos_lock();
    idx = ddos_entry_index(ip, now);
    if (idx < 0) { ddos_unlock(); return 1; }
    e = &ddos_state->entries[idx];
    for (j = 0; j < WORKER_SLOTS; ++j) {
        active += ddos_state->active[idx][j];
        total += ddos_state->total[j];
    }
    if (now < e->window || now - e->window >= 60) { e->window = now; e->requests = 0; }
    if (e->blocked_until > now || active >= DDOS_MAX_CONNECTIONS_PER_IP ||
        total >= DDOS_MAX_TOTAL_CONNECTIONS || e->requests >= DDOS_MAX_REQUESTS_PER_MINUTE) {
        e->blocked_until = now + DDOS_TEMPORARY_BLOCK_SECONDS;
        reject = 1;
    } else {
        ++e->requests;
        ++ddos_state->active[idx][worker_slot];
        ++ddos_state->total[worker_slot];
    }
    ddos_unlock();
    return reject;
}
static void ddos_release(httpd_conn* hc) {
    char ip[64]; int i;
    if (!cfg_ddos_enabled || !ddos_state) return;
    snprintf(ip, sizeof ip, "%s", httpd_ntoa(&hc->client_addr));
    ddos_lock();
    for (i = 0; i < DDOS_TRACKED_IPS; ++i)
        if (strcmp(ddos_state->entries[i].ip, ip) == 0) {
            if (ddos_state->active[i][worker_slot]) --ddos_state->active[i][worker_slot];
            if (ddos_state->total[worker_slot]) --ddos_state->total[worker_slot];
            break;
        }
    ddos_unlock();
}

#endif


/* The connection states. */
#define CNST_FREE 0
#define CNST_READING 1
#define CNST_SENDING 2
#define CNST_PAUSING 3
#define CNST_LINGERING 4

#if THTTPD_KEEPALIVE_MAX_REQUESTS < 1 || THTTPD_KEEPALIVE_IDLE_SECONDS < 1
#error "HTTP/1.1 keep-alive limits must be positive"
#endif

static httpd_server* hs = (httpd_server*) 0;
int terminate = 0;
time_t start_time, stats_time;
long stats_connections;
off_t stats_bytes;
int stats_simultaneous;

static volatile sig_atomic_t got_usr2, supervisor_stats;
static volatile sig_atomic_t supervisor_hup;
static void supervisor_handle_hup(int sig) { (void)sig; supervisor_hup = 1; }
static int structured_stats = 0;
static int reuse_port_enabled = 0;
static char* metrics_socket;
static char* metrics_publish_path;
static volatile sig_atomic_t metrics_publish_requested;
static void supervisor_metrics_publish(int sig) {
    (void)sig;
    metrics_publish_requested = 1;
}
static int metrics_fd = -1;
static int static_only_vhost_count = 0;
static void supervisor_usr2(int sig) { (void)sig; supervisor_stats = 1; }
static volatile int got_hup, got_usr1, watchdog_flag;

/* Forwards. */
static void parse_args(int argc, char** argv);
static void cli_print_help(FILE *out);
static void cli_error(const char *description, const char *argument);
static int cli_has_value(const char *arg);
static int cli_is_switch(const char *arg);
static void read_config(char* filename);
static void load_default_config(void);
static void validate_config(void);
static int structured_access_logs = 0;
static int check_config_only = 0;
static const char* loaded_config = (const char*) 0;
static void value_required(char* name, char* value);
static void no_value_required(char* name, char* value);
static char* e_strdup(char* oldstr);
static void lookup_hostname(httpd_sockaddr* sa4P, size_t sa4_len, int* gotv4P,
        httpd_sockaddr* sa6P, size_t sa6_len, int* gotv6P);
static void read_throttlefile(char* tf);
static void shut_down(void);
static int handle_newconnect(struct timeval* tvP, int listen_fd);
static void handle_read(connecttab* c, struct timeval* tvP);
static void handle_send(connecttab* c, struct timeval* tvP);
static void handle_linger(connecttab* c, struct timeval* tvP);
static int check_throttles(connecttab* c);
static void clear_throttles(connecttab* c, struct timeval* tvP);
static void update_throttles(ClientData client_data, struct timeval* nowP);
static void finish_connection(connecttab* c, struct timeval* tvP);
static void clear_connection(connecttab* c, struct timeval* tvP);
static void really_clear_connection(connecttab* c, struct timeval* tvP);
static void idle(ClientData client_data, struct timeval* nowP);
static void wakeup_connection(ClientData client_data, struct timeval* nowP);
static void linger_clear_connection(ClientData client_data,
        struct timeval* nowP);
static void occasional(ClientData client_data, struct timeval* nowP);
#ifdef STATS_TIME
static void show_stats(ClientData client_data, struct timeval* nowP);
#endif /* STATS_TIME */
static void logstats(struct timeval* nowP);
static void thttpd_logstats(long secs);

/* SIGTERM and SIGINT say to exit immediately. */
static void handle_term(int sig) {
    /* Don't need to set up the handler again, since it's a one-shot. */

    shut_down();
    syslog(LOG_NOTICE, "exiting due to signal %d", sig);
    closelog();
    exit(1);
}

/* Reap exited children so they do not remain as zombies. */
static void handle_chld(int sig) {
    const int oerrno = errno;
    pid_t pid;
    int status;

#ifndef HAVE_SIGSET
    /* Set up handler again. */
    (void) signal(SIGCHLD, handle_chld);
#endif /* ! HAVE_SIGSET */

    /* Reap defunct children until there aren't any more. */
    for (;;) {
#ifdef HAVE_WAITPID
        pid = waitpid( (pid_t) -1, &status, WNOHANG );
#else /* HAVE_WAITPID */
        pid = wait3(&status, WNOHANG, (struct rusage*) 0);
#endif /* HAVE_WAITPID */
        if ((int) pid == 0) /* none left */
            break;
        if ((int) pid < 0) {
            if (errno == EINTR || errno == EAGAIN)
                continue;
            /* ECHILD shouldn't happen with the WNOHANG option,
             ** but with some kernels it does anyway.  Ignore it.
             */
            if (errno != ECHILD)
                syslog(LOG_ERR, "child wait - %m");
            break;
        }
        /* Decrement the CGI count.  Note that this is not accurate, since
         ** each CGI can involve two or even three child processes.
         ** Decrementing for each child means that when there is heavy CGI
         ** activity, the count will be lower than it should be, and therefore
         ** more CGIs will be allowed than should be.
         */
        if (hs != (httpd_server*) 0) {
            --hs->cgi_count;
            if (hs->cgi_count < 0)
                hs->cgi_count = 0;
        }
    }

    /* Restore previous errno. */
    errno = oerrno;
}

/* SIGHUP says to re-open the log file. */
static void handle_hup(int sig) {
    const int oerrno = errno;

#ifndef HAVE_SIGSET
    /* Set up handler again. */
    (void) signal(SIGHUP, handle_hup);
#endif /* ! HAVE_SIGSET */

    /* Just set a flag that we got the signal. */
    got_hup = 1;

    /* Restore previous errno. */
    errno = oerrno;
}

/* SIGUSR1 says to exit as soon as all current connections are done. */
static void handle_usr1(int sig) {
    /* Don't need to set up the handler again, since it's a one-shot. */

    /* Defer listener removal and shutdown until the event loop.
     * close(), syslog() and exit() are unsafe in a signal handler. */
    got_usr1 = 1;

    /* Don't need to restore old errno, since we didn't do any syscalls. */
}

/* SIGUSR2 says to generate the stats syslogs immediately. */
static void handle_usr2(int sig) {
    const int oerrno = errno;

#ifndef HAVE_SIGSET
    /* Set up handler again. */
    (void) signal(SIGUSR2, handle_usr2);
#endif /* ! HAVE_SIGSET */

    /* Syslog, time and floating point are not signal-safe. */
    got_usr2 = 1;

    /* Restore previous errno. */
    errno = oerrno;
}

/* SIGALRM is used as a watchdog. */
static void handle_alrm(int sig) {
    const int oerrno = errno;

    /* If nothing has been happening */
    if (!watchdog_flag) {
        /* Try changing dirs to someplace we can write. */
        (void) chdir("/tmp");
        /* Dump core. */
        abort();
    }
    watchdog_flag = 0;

#ifndef HAVE_SIGSET
    /* Set up handler again. */
    (void) signal(SIGALRM, handle_alrm);
#endif /* ! HAVE_SIGSET */
    /* Set up alarm again. */
    (void) alarm(OCCASIONAL_TIME * 3);

    /* Restore previous errno. */
    errno = oerrno;
}

/* Never follow links in the log directory.  Rotation is deliberately
 * disabled if the directory is writable by anyone except its owner. */
static int
log_directory(char *name, size_t len, char *base, size_t base_len)
{
    const char *slash;
    struct stat st;
    int fd;
    if (!logfile || (slash = strrchr(logfile, '/')) == NULL ||
        slash[1] == '\0' || strlen(slash + 1) >= base_len ||
        (size_t)(slash - logfile) + 1 >= len) {
        errno = EINVAL;
        return -1;
    }
    memcpy(name, logfile, (size_t)(slash - logfile));
    name[slash - logfile] = '\0';
    if (!name[0]) strcpy(name, "/");
    strcpy(base, slash + 1);
    fd = open(name, O_RDONLY | O_DIRECTORY | O_CLOEXEC | O_NOFOLLOW);
    if (fd < 0) return -1;
    if (fstat(fd, &st) || !S_ISDIR(st.st_mode) ||
        (st.st_mode & 0022) || (st.st_uid != 0 && st.st_uid != geteuid())) {
        close(fd);
        errno = EPERM;
        return -1;
    }
    return fd;
}

static int
log_entry_stat(int dirfd, const char *name, struct stat *st)
{
    if (fstatat(dirfd, name, st, AT_SYMLINK_NOFOLLOW) < 0)
        return errno == ENOENT ? 0 : -1;
    if (!S_ISREG(st->st_mode) || st->st_nlink != 1 ||
        st->st_uid != geteuid()) {
        errno = EPERM;
        return -1;
    }
    return 1;
}

static FILE *
open_safe_log(void)
{
    char directory[MAXPATHLEN + 1], base[MAXPATHLEN + 1];
    struct stat st;
    int dirfd, fd;
    FILE *fp;
    dirfd = log_directory(directory, sizeof(directory), base, sizeof(base));
    if (dirfd < 0) return NULL;
    fd = openat(dirfd, base, O_WRONLY | O_APPEND | O_CREAT |
                O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK, 0600);
    close(dirfd);
    if (fd < 0) return NULL;
    if (fstat(fd, &st) || !S_ISREG(st.st_mode) || st.st_nlink != 1 ||
        st.st_uid != geteuid()) {
        close(fd);
        errno = EPERM;
        return NULL;
    }
    fp = fdopen(fd, "a");
    if (!fp) close(fd);
    return fp;
}

static void
rotate_logfile(void)
{
    char directory[MAXPATHLEN + 1], base[MAXPATHLEN + 1];
    char from[MAXPATHLEN + 48], to[MAXPATHLEN + 48];
    struct stat current, opened;
    struct flock lock;
    int dirfd = -1, status, n, rotated = 0;
    FILE *fp;
    time_t now;

    if (!log_rotate_size || log_rotate_lock_fd < 0 || no_log ||
        !hs || !hs->logfp || !logfile) return;
    now = time(NULL);
    if (now == log_rotate_checked) return;
    log_rotate_checked = now;
    memset(&lock, 0, sizeof(lock));
    lock.l_type = F_WRLCK;
    lock.l_whence = SEEK_SET;
    if (fcntl(log_rotate_lock_fd, F_SETLK, &lock) != 0) return;

    dirfd = log_directory(directory, sizeof(directory), base, sizeof(base));
    if (dirfd < 0) goto failure;
    status = log_entry_stat(dirfd, base, &current);
    if (status < 0) goto failure;
    if (status == 1 && (unsigned long long)current.st_size >= log_rotate_size) {
        /* Validate the complete rotation chain before changing anything. */
        for (n = 1; n <= log_rotate_keep; ++n) {
            if (snprintf(from, sizeof(from), "%s.%d", base, n) >= (int)sizeof(from) ||
                log_entry_stat(dirfd, from, &opened) < 0) goto failure;
        }
        for (n = log_rotate_keep; n >= 1; --n) {
            if (snprintf(from, sizeof(from), "%s.%d", base, n) >= (int)sizeof(from)) goto failure;
            if (n == log_rotate_keep) {
                if (unlinkat(dirfd, from, 0) && errno != ENOENT) goto failure;
            } else {
                if (snprintf(to, sizeof(to), "%s.%d", base, n + 1) >= (int)sizeof(to)) goto failure;
                if (renameat(dirfd, from, dirfd, to) && errno != ENOENT) goto failure;
            }
        }
        if (log_rotate_keep > 0) {
            if (snprintf(to, sizeof(to), "%s.1", base) >= (int)sizeof(to) ||
                renameat(dirfd, base, dirfd, to) != 0) goto failure;
        } else if (unlinkat(dirfd, base, 0) != 0) goto failure;
        rotated = 1;
    }
    status = log_entry_stat(dirfd, base, &current);
    if (status < 0 || fstat(fileno(hs->logfp), &opened) != 0) goto failure;
    if (rotated || status == 0 || current.st_dev != opened.st_dev ||
        current.st_ino != opened.st_ino) {
        fp = open_safe_log();
        if (!fp) goto failure;
        httpd_set_logfp(hs, fp);
    }
    goto done;
failure:
    syslog(LOG_ERR, "secure access log rotation failed: %m");
done:
    if (dirfd >= 0) close(dirfd);
    lock.l_type = F_UNLCK;
    if (fcntl(log_rotate_lock_fd, F_SETLK, &lock) != 0)
        syslog(LOG_ERR, "access log rotation unlock failed: %m");
}

static void rotate_log_timer(ClientData data, struct timeval *now) {
    (void)data;
    (void)now;
    rotate_logfile();
}

static void re_open_logfile(void) {
    FILE* logfp;

    if (no_log || hs == (httpd_server*) 0)
        return;

    /* Re-open the log file. */
    if (logfile != (char*) 0 && strcmp(logfile, "-") != 0) {
        syslog(LOG_NOTICE, "re-opening logfile");
        logfp = log_rotate_size ? open_safe_log() : fopen(logfile, "a");
        if (logfp == (FILE*) 0) {
            syslog(LOG_CRIT, "re-opening %.80s - %m", logfile);
            return;
        }
        (void) fcntl(fileno(logfp), F_SETFD, 1);
        httpd_set_logfp(hs, logfp);
    }
}

int main(int argc, char** argv) {
    char* cp;
    struct passwd* pwd;
    uid_t uid = 32767;
    gid_t gid = 32767;
    char cwd[MAXPATHLEN + 1];
    FILE* logfp;
    int num_ready;
    int cnum;
    connecttab* c;
    httpd_conn* hc;
    httpd_sockaddr sa4;
    httpd_sockaddr sa6;
    int gotv4, gotv6;
    struct timeval tv;
    int generation_ready_fd = -1;

    /* Management mode must not parse or launch a new server instance.
     * Exactly this interface is supported: thttpd -s reload. */
    if (argc > 1 && strcmp(argv[1], "-s") == 0) {
        if (argc != 3 || strcmp(argv[2], "reload") != 0) {
            fprintf(stderr, "usage: thttpd -s reload\n");
            return 1;
        }
        return thttpd_signal_reload();
    }

    /* Help and version must work without a config file or daemon re-exec. */
    if (argc == 2 &&
        (strcmp(argv[1], "--help") == 0 || strcmp(argv[1], "-?") == 0)) {
        cli_print_help(stdout);
        return 0;
    }
    if (argc == 2 && strcmp(argv[1], "-V") == 0) {
        printf("%s\n", SERVER_SOFTWARE);
        return 0;
    }

    /* Configuration checks do not need writable process titles.
     * Avoid allocating copies of argv/environ for this short-lived path. */
    {
        int i, checking = 0;
        for (i = 1; i < argc; ++i)
            if (strcmp(argv[i], "--check-config") == 0)
                checking = 1;
        if (!checking) {
            thttpd_title_reserve(&argc, &argv);
            thttpd_title_init(argc, argv);
#ifdef __linux__
            if (thttpd_title_had_padding && argc > 1 && strlen(argv[argc - 1]) == 511 &&
                strspn(argv[argc - 1], " ") == 511) {
                /* The re-exec padding argument is never used after parsing. */
                if (thttpd_title_initialized)
                    free(argv[argc - 1]);
                --argc;
                argv[argc] = NULL;
            }
#endif
        }
    }
    argv0 = argv[0];
    if (!realpath(argv0, process_executable))
        snprintf(process_executable, sizeof(process_executable), "%s", argv0);

    cp = strrchr(argv0, '/');
    if (cp != (char*) 0)
        ++cp;
    else
        cp = argv0;
    openlog(cp, LOG_NDELAY | LOG_PID, LOG_FACILITY);

    /* Handle command-line arguments. */
    parse_args(argc, argv);
    httpd_set_keepalive_enabled(keepalive_enabled);

    if (check_config_only) {
        validate_config();
        printf("Configuration OK: %s\nport=%u protocol=%s workers=%d chroot=%d user=%s\n",
               loaded_config ? loaded_config : "(command line)", (unsigned)port,
               listen_protocol == 4 ? "ipv4" : listen_protocol == 6 ? "ipv6" : "both", worker_count, do_chroot, user);
        return 0;
    }

    /* The stable reload master remains outside chroot, while each generation
     * starts from the complete configuration and drops privileges. */
    generation_ready_fd = generation_master_start(
            argc, argv, process_executable, loaded_config, pidfile, debug);
    if (generation_ready_fd >= 0) debug = 1; /* Already supervised; no daemon(). */

    /* Pin the configuration directory and baseline before chroot and
     * privilege drop so native reload can read atomically replaced files. */
    if (native_reload_init(loaded_config) < 0) {
        perror("native reload configuration snapshot");
        exit(1);
    }

    /* Read zone info now, in case we chroot(). */
    tzset();

    /* Look up hostname now, in case we chroot(). */
    lookup_hostname(&sa4, sizeof(sa4), &gotv4, &sa6, sizeof(sa6), &gotv6);
    if (listen_protocol == 4) gotv6 = 0;
    else if (listen_protocol == 6) gotv4 = 0;
    if ((listen_protocol == 4 && !gotv4) ||
        (listen_protocol == 6 && !gotv6) ||
        (listen_protocol == 46 && (!gotv4 || !gotv6))) {
        fprintf(stderr, "requested protocol address family is unavailable for this host\n");
        exit(1);
    }
    if (!(gotv4 || gotv6)) {
        syslog(LOG_ERR, "can't find any valid address");
        (void) fprintf(stderr, "%s: can't find any valid address\n", argv0);
        exit(1);
    }

    /* Throttle file. */
    numthrottles = 0;
    maxthrottles = 0;
    throttles = (throttletab*) 0;
    if (throttlefile != (char*) 0)
        read_throttlefile(throttlefile);

    /* If we're root and we're going to become another user, get the uid/gid
     ** now.
     */
    if (getuid() == 0) {
        pwd = getpwnam(user);
        if (pwd == (struct passwd*) 0) {
            syslog(LOG_CRIT, "unknown user - '%.80s'", user);
            (void) fprintf(stderr, "%s: unknown user - '%s'\n", argv0, user);
            exit(1);
        }
        uid = pwd->pw_uid;
        gid = pwd->pw_gid;
    }

    if (log_rotate_size != 0 && logfile != NULL &&
        strcmp(logfile, "-") != 0 && strcmp(logfile, "/dev/null") != 0) {
        char lockpath[MAXPATHLEN + 48];
        if (snprintf(lockpath, sizeof(lockpath), "%s.rotate.lock", logfile) >= (int)sizeof(lockpath)) {
            fprintf(stderr, "log rotation lock path too long\n");
            exit(1);
        }
        log_rotate_lock_fd = open(lockpath, O_CREAT | O_RDWR | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK, 0600);
        if (log_rotate_lock_fd < 0) { perror("log rotation lock"); exit(1); }
        {
            struct stat lockst;
            if (fstat(log_rotate_lock_fd, &lockst) || !S_ISREG(lockst.st_mode) ||
                lockst.st_nlink != 1 || (lockst.st_mode & 0077)) {
                fprintf(stderr, "unsafe log rotation lock file\n"); exit(1);
            }
        }
        if (getuid() == 0 && fchown(log_rotate_lock_fd, uid, gid) != 0) {
            perror("chown log rotation lock"); exit(1);
        }
    }

    /* Log file. */
    if (logfile != (char*) 0) {
        if (strcmp(logfile, "/dev/null") == 0) {
            no_log = 1;
            logfp = (FILE*) 0;
        } else if (strcmp(logfile, "-") == 0)
            logfp = stdout;
        else {
            logfp = log_rotate_size ? open_safe_log() : fopen(logfile, "a");
            if (logfp == (FILE*) 0) {
                syslog(LOG_CRIT, "%.80s - %m", logfile);
                perror(logfile);
                exit(1);
            }
            if (logfile[0] != '/') {
                syslog(LOG_WARNING,
                        "logfile is not an absolute path, "
                        "you may not be able to re-open it");
                (void) fprintf(stderr,
                        "%s: logfile is not an absolute path, "
                        "you may not be able to re-open it\n",
                        argv0);
            }
            (void) fcntl(fileno(logfp), F_SETFD, 1);
            if (getuid() == 0) {
                /* If we are root then we chown the log file to the user we'll
                 ** be switching to.
                 */
                if (fchown(fileno(logfp), uid, gid) < 0) {
                    syslog(LOG_WARNING, "fchown logfile - %m");
                    perror("fchown logfile");
                }
            }
        }
    } else
        logfp = (FILE*) 0;

    /* Switch directories if requested. */
    if (dir != (char*) 0) {
        if (chdir(dir) < 0) {
            syslog(LOG_CRIT, "chdir - %m");
            perror("chdir");
            exit(1);
        }
    }
#ifdef USE_USER_DIR
    else if ( getuid() == 0 )
    {
        /* No explicit directory was specified, we're root, and the
         ** USE_USER_DIR option is set - switch to the specified user's
         ** home dir.
         */
        if ( chdir( pwd->pw_dir ) < 0 )
        {
            syslog( LOG_CRIT, "chdir - %m" );
            perror( "chdir" );
            exit( 1 );
        }
    }
#endif /* USE_USER_DIR */

    if (do_vhost && httpd_validate_named_vhost_roots() != 0) {
        fprintf(stderr, "%s: ERROR: a named vhost root is missing, not a directory, or is a symlink\n", argv0);
        return 1;
    }

    /* Get current directory and retain the pre-chroot serving path for ps. */
    if (!getcwd(cwd, sizeof(cwd) - 1)) {
        perror("getcwd document root");
        return 1;
    }
    snprintf(process_docroot, sizeof(process_docroot), "%s", cwd);
    if (cwd[strlen(cwd) - 1] != '/')
        (void) strcat(cwd, "/");

    /* Fail visibly before daemonization closes stderr. In particular, root
     * privilege/chroot violations must never cause a silent background exit.
     * Keep the checks below as defence in depth. */
    if (geteuid() == 0) {
        if (uid == 0 || gid == 0 || !user || !*user) {
            fprintf(stderr, "%s: ERROR: refusing root HTTP workers; set user to a non-root account in thttpd.conf\n", argv0);
            return 1;
        }
        if (!do_chroot) {
            fprintf(stderr, "%s: ERROR: root startup requires chroot=1 in thttpd.conf. "
                    "Alternatively launch thttpd as a non-root account with chroot=0.\n", argv0);
            return 1;
        }
    } else if (getuid() == 0 || getgid() == 0 || getegid() == 0) {
        fprintf(stderr, "%s: ERROR: refusing mixed root/non-root credentials\n", argv0);
        return 1;
    }

    /* Create shared DDoS lock and accounting before chroot and privilege drop.
     * The lock is immediately unlinked and its descriptor is inherited by
     * prefork workers; the document root needs no writable /tmp.
     * Keep stderr available for startup failures.
     */
#if DDOS_ENABLED
    if (cfg_ddos_enabled) ddos_init_shared();
#endif

    if (!debug) {
        /* We're not going to use stdin stdout or stderr from here on, so close
         ** them to save file descriptors.
         */
        (void) fclose(stdin);
        if (logfp != stdout)
            (void) fclose(stdout);
        (void) fclose(stderr);

        /* Daemonize - make ourselves a subprocess. */
#ifdef HAVE_DAEMON
        if ( daemon( 1, 1 ) < 0 )
        {
            syslog( LOG_CRIT, "daemon - %m" );
            exit( 1 );
        }
#else /* HAVE_DAEMON */
        switch (fork()) {
        case 0:
            break;
        case -1:
            syslog(LOG_CRIT, "fork - %m");
            exit(1);
        default:
            exit(0);
        }
#ifdef HAVE_SETSID
        (void) setsid();
#endif /* HAVE_SETSID */
#endif /* HAVE_DAEMON */
    } else {
        /* Even if we don't daemonize, we still want to disown our parent
         ** process.
         */
#ifdef HAVE_SETSID
        (void) setsid();
#endif /* HAVE_SETSID */
    }

    if (pidfile != (char*) 0 && generation_ready_fd < 0) {
        /* Standalone mode only: generations use the stable master PID. */
        FILE* pidfp = fopen(pidfile, "w");
        if (pidfp == (FILE*) 0) {
            syslog(LOG_CRIT, "%.80s - %m", pidfile);
            exit(1);
        }
        (void) fprintf(pidfp, "%d\n", (int) getpid());
        (void) fclose(pidfp);
    }

    /* Initialize the fdwatch package.  Have to do this before chroot,
     ** if /dev/poll is used.
     */
    max_connects = fdwatch_get_nfiles();
    if (max_connects < 0) {
        syslog(LOG_CRIT, "fdwatch initialization failure");
        exit(1);
    }
    max_connects -= SPARE_FDS;

    /* Resolve supplementary groups before chroot hides the account database.
     ** Never continue as root with an incomplete privilege transition.
     */
    if (geteuid() == 0) {
        if (uid == 0 || gid == 0 || !user || !*user) {
            fprintf(stderr, "refusing to run HTTP workers as root: configure a non-root user\n");
            exit(1);
        }
        if (!do_chroot) {
            fprintf(stderr, "root startup requires chroot; set chroot in thttpd.conf or start as an unprivileged user\n");
            exit(1);
        }
        if (initgroups(user, gid) < 0) {
            syslog(LOG_CRIT, "initgroups - %m");
            exit(1);
        }
    }

    /* Chroot if requested. */
    if (do_chroot) {
        if (chroot(cwd) < 0) {
            syslog(LOG_CRIT, "chroot - %m");
            perror("chroot");
            exit(1);
        }
        /* If we're logging and the logfile's pathname begins with the
         ** chroot tree's pathname, then elide the chroot pathname so
         ** that the logfile pathname still works from inside the chroot
         ** tree.
         */
        if (logfile != (char*) 0 && strcmp(logfile, "-") != 0) {
            if (strncmp(logfile, cwd, strlen(cwd)) == 0) {
                (void) memmove(logfile, &logfile[strlen(cwd) - 1], strlen(&logfile[strlen(cwd) - 1]) + 1);
                /* (We already guaranteed that cwd ends with a slash, so leaving
                 ** that slash in logfile makes it an absolute pathname within
                 ** the chroot tree.)
                 */
            } else {
                syslog(LOG_WARNING,
                        "logfile is not within the chroot tree, "
                        "you will not be able to re-open it");
                (void) fprintf(stderr,
                        "%s: logfile is not within the chroot tree, "
                        "you will not be able to re-open it\n",
                        argv0);
            }
        }
        (void) strcpy(cwd, "/");
        /* Always chdir to / after a chroot. */
        if (chdir(cwd) < 0) {
            syslog(LOG_CRIT, "chroot chdir - %m");
            perror("chroot chdir");
            exit(1);
        }
    }

    /* Switch directories again if requested. */
    if (data_dir != (char*) 0) {
        if (chdir(data_dir) < 0) {
            syslog(LOG_CRIT, "data_dir chdir - %m");
            perror("data_dir chdir");
            exit(1);
        }
    }

    /* Set up to catch signals. */
#ifdef HAVE_SIGSET
    (void) signal( SIGTERM, handle_term );
    (void) signal( SIGINT, handle_term );
    (void) signal( SIGCHLD, handle_chld );
    (void) signal( SIGPIPE, SIG_IGN ); /* get EPIPE instead */
    (void) signal( SIGHUP, handle_hup );
    (void) signal( SIGUSR1, handle_usr1 );
    (void) signal( SIGUSR2, handle_usr2 );
    (void) signal( SIGALRM, handle_alrm );
#else /* HAVE_SIGSET */
    (void) signal(SIGTERM, handle_term);
    (void) signal(SIGINT, handle_term);
    (void) signal(SIGCHLD, handle_chld);
    (void) signal(SIGPIPE, SIG_IGN); /* get EPIPE instead */
    (void) signal(SIGHUP, handle_hup);
    (void) signal(SIGUSR1, handle_usr1);
    (void) signal(SIGUSR2, handle_usr2);
    (void) signal(SIGALRM, handle_alrm);
#endif /* HAVE_SIGSET */
    got_hup = 0;
    got_usr1 = 0;
    got_usr2 = 0;
    watchdog_flag = 0;
    (void) alarm(OCCASIONAL_TIME * 3);

    /* Initialize the timer package. */
    tmr_init();

    httpd_set_structured_logs(structured_access_logs);
    httpd_set_reuse_port(reuse_port_enabled || generation_ready_fd >= 0);

    /* Initialize the HTTP layer.  Got to do this before giving up root,
     ** so that we can bind to a privileged port.
     */
    hs = httpd_initialize(hostname, gotv4 ? &sa4 : (httpd_sockaddr*) 0,
            gotv6 ? &sa6 : (httpd_sockaddr*) 0, port, cgi_pattern, cgi_limit,
            charset, p3p, max_age, cwd, no_log, logfp, no_symlink_check,
            do_vhost, do_global_passwd, url_pattern, local_pattern,
            no_empty_referrers);
    if (hs == (httpd_server*) 0)
        exit(1);

    /* Set up the occasional timer. */
    if (tmr_create((struct timeval*) 0, occasional, JunkClientData,
            OCCASIONAL_TIME * 1000L, 1) == (Timer*) 0) {
        syslog(LOG_CRIT, "tmr_create(occasional) failed");
        exit(1);
    }
    /* Set up the idle timer. */
    if (tmr_create((struct timeval*) 0, idle, JunkClientData, 5 * 1000L, 1)
            == (Timer*) 0) {
        syslog(LOG_CRIT, "tmr_create(idle) failed");
        exit(1);
    }
    if (numthrottles > 0) {
        /* Set up the throttles timer. */
        if (tmr_create((struct timeval*) 0, update_throttles, JunkClientData,
                THROTTLE_TIME * 1000L, 1) == (Timer*) 0) {
            syslog(LOG_CRIT, "tmr_create(update_throttles) failed");
            exit(1);
        }
    }
#ifdef STATS_TIME
    /* Set up the stats timer. */
    if (tmr_create((struct timeval*) 0, show_stats, JunkClientData,
            STATS_TIME * 1000L, 1) == (Timer*) 0) {
        syslog(LOG_CRIT, "tmr_create(show_stats) failed");
        exit(1);
    }
#endif /* STATS_TIME */
    start_time = stats_time = time((time_t*) 0);
    stats_connections = 0;
    stats_bytes = 0;
    stats_simultaneous = 0;

    /* If we're root, try to become someone else. */
    if (geteuid() == 0) {
        /* Supplementary groups were set before chroot. */
        if (setgid(gid) < 0) {
            syslog(LOG_CRIT, "setgid - %m");
            exit(1);
        }
        /* initgroups() was needed before chroot to resolve the account,
         * but retaining supplementary groups would grant the HTTP workers
         * access to files beyond their primary group. Drop them while we
         * still have the privilege to do so, and fail closed on error. */
        if (setgroups(0, NULL) < 0) {
            syslog(LOG_CRIT, "setgroups - %m");
            exit(1);
        }
#ifdef HAVE_SETLOGIN
        /* Set login name. */
        (void) setlogin( user );
#endif /* HAVE_SETLOGIN */
        /* Set uid. */
        if (setuid(uid) < 0) {
            syslog(LOG_CRIT, "setuid - %m");
            exit(1);
        }
        if (geteuid() != uid || getegid() != gid) {
            syslog(LOG_CRIT, "privilege drop did not set the requested identity");
            exit(1);
        }
    }
    /* All HTTP workers and the supervisor must be permanently unprivileged. */
    if (geteuid() == 0 || getuid() == 0 || getegid() == 0 || getgid() == 0) {
        fprintf(stderr, "refusing to run HTTP daemon with root credentials\n");
        exit(1);
    }
#ifdef __linux__
    if (prctl(PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) != 0) {
        perror("PR_SET_NO_NEW_PRIVS");
        exit(1);
    }
    /* Do not allow a compromised worker to expose process memory through
     * core dumps or ordinary same-UID ptrace/proc inspection.  Apply this
     * before forking so all HTTP workers inherit the restriction. */
    {
        struct rlimit core_limit = { 0, 0 };
        if (setrlimit(RLIMIT_CORE, &core_limit) != 0) {
            perror("setrlimit(RLIMIT_CORE)");
            exit(1);
        }
        if (prctl(PR_SET_DUMPABLE, 0, 0, 0, 0) != 0) {
            perror("PR_SET_DUMPABLE");
            exit(1);
        }
    }
#endif

    /* Shared DDoS accounting was initialized before chroot and is inherited. */

    /* Monitoring is off unless explicitly enabled. With one worker, an
     * opted-in metrics socket also enables a small unprivileged supervisor. */
    if (metrics_socket) {
        if (generation_ready_fd >= 0) {
            char alias[108];
            int n;
            metrics_publish_path = metrics_socket;
            n = snprintf(alias, sizeof(alias), "%s.gen.%ld",
                         metrics_socket, (long)getpid());
            if (n < 0 || n >= (int)sizeof(alias)) {
                syslog(LOG_CRIT, "metrics_socket too long for generation handoff");
                exit(1);
            }
            metrics_socket = e_strdup(alias);
        }
        if (admin_metrics_shared_init() < 0) {
            perror("metrics shared counters");
            exit(1);
        }
        metrics_fd = admin_metrics_listen(metrics_socket);
        if (metrics_fd < 0) {
            perror("metrics_socket");
            exit(1);
        }
    }

    /* Prefork event-loop workers. The supervisor retains the PID file and
     * monitors the workers; every child shares the already-bound listeners.
     * DDoS request and active-connection limits are shared across workers.
     */
    if (worker_count > 1 || metrics_socket) {
        thttpd_set_title("thttpd: %s [listener:%u] [root:%s]", process_executable, (unsigned)port, process_docroot);
        pid_t *children = calloc((size_t)worker_count, sizeof(*children));
        int i, alive = 0;
        if (!children) { perror("calloc workers"); exit(1); }
        for (i = 0; i < worker_count; ++i) {
            pid_t child = fork();
            if (child < 0) { perror("fork worker"); supervisor_stop = 1; break; }
            if (child == 0) {
                worker_slot = i;
                if (metrics_fd >= 0) { (void)close(metrics_fd); metrics_fd = -1; }
                thttpd_set_title("thttpd: worker [privsep:%u]", (unsigned)port);
                free(children);
                if (fdwatch_after_fork() < 0) _exit(1);
                /* Worker CGI children must be reaped by the normal handler. */
                break;
            }
            children[i] = child;
            ++alive;
        }
        if (i == worker_count || supervisor_stop) {
            /* Only actual HTTP workers can report event-loop readiness. */
            generation_worker_supervisor_close(generation_ready_fd);
            generation_ready_fd = -1;
            int status, shutting_down = supervisor_stop;
            int graceful_notified = 0;
            time_t restart_window = time(NULL);
            unsigned int restarts = 0;
            signal(SIGHUP, supervisor_handle_hup);
            signal(SIGTERM, supervisor_signal);
            signal(SIGINT, supervisor_signal);
            signal(SIGUSR1, supervisor_signal);
            signal(SIGCHLD, SIG_DFL);
            signal(SIGALRM, SIG_IGN);
            signal(SIGUSR2, supervisor_usr2);
            if (metrics_publish_path)
                signal(SIGWINCH, supervisor_metrics_publish);
            /* Supervisor retains listeners for crash-restarted workers. */
            while (alive > 0) {
                pid_t done;
                if (supervisor_stop && !shutting_down) shutting_down = 1;
                if (metrics_publish_requested) {
                    metrics_publish_requested = 0;
                    if (metrics_publish_path && metrics_fd >= 0) {
                        if (rename(metrics_socket, metrics_publish_path) == 0) {
                            /* Cleanup checks the original socket inode, so
                             * old generations cannot unlink our replacement. */
                            metrics_socket = metrics_publish_path;
                            metrics_publish_path = (char*)0;
                            syslog(LOG_NOTICE, "published new generation metrics socket");
                        } else
                            syslog(LOG_ERR, "could not publish generation metrics socket: %m");
                    }
                }
                if (supervisor_hup) {
                    int new_access = structured_access_logs;
                    int new_stats = structured_stats;
                    supervisor_hup = 0;
                    if (native_reload_apply(&new_access, &new_stats) < 0) {
                        syslog(LOG_ERR, "SIGHUP: configuration changed outside live-safe log/stats settings; keeping existing workers");
                    } else {
                        structured_access_logs = new_access;
                        structured_stats = new_stats;
                        for (i = 0; i < worker_count; ++i)
                            if (children[i] > 0) (void)kill(children[i], SIGHUP);
                        syslog(LOG_NOTICE, "SIGHUP: applied log_format/stats_format and reopened worker logs");
                    }
                }
                if (metrics_fd >= 0)
                    admin_metrics_serve(metrics_fd, (unsigned)worker_count, getpid());
                if (supervisor_stats) {
                    supervisor_stats = 0;
                    for (i = 0; i < worker_count; ++i)
                        if (children[i] > 0) (void)kill(children[i], SIGUSR2);
                }
                if (shutting_down) {
                    if (supervisor_graceful) {
                        if (!graceful_notified) {
                            /* The supervisor does not accept clients, but it
                             * still owns the bound listeners. During a
                             * SO_REUSEPORT generation handover those sockets
                             * could otherwise receive and queue new
                             * connections with no accepting worker. Release
                             * them before asking workers to drain. Each
                             * worker owns separate inherited descriptors. */
                            httpd_unlisten(hs);
                            for (i = 0; i < worker_count; ++i)
                                if (children[i] > 0) (void)kill(children[i], SIGUSR1);
                            graceful_notified = 1;
                        }
                    } else {
                        for (i = 0; i < worker_count; ++i)
                            if (children[i] > 0) (void)kill(children[i], SIGTERM);
                    }
                }
                done = waitpid(-1, &status, WNOHANG);
                if (done == 0) {
                    struct timespec pause_time = { 0, 100000000L };
                    nanosleep(&pause_time, NULL);
                    continue;
                }
                if (done < 0) {
                    if (errno == EINTR) continue;
                    if (errno == ECHILD) break;
                    perror("waitpid"); break;
                }
                for (i = 0; i < worker_count; ++i) {
                    if (children[i] != done) continue;
                    children[i] = 0;
                    --alive;
                    admin_metrics_reset_worker(i);
#if DDOS_ENABLED
                    ddos_reset_slot(i);
#endif
                    if (!shutting_down) {
                        time_t now = time(NULL);
                        if (now - restart_window >= 60) { restart_window = now; restarts = 0; }
                        if (++restarts > 10) {
                            syslog(LOG_CRIT, "worker restart limit exceeded; stopping");
                            shutting_down = 1;
                        } else {
                            pid_t child;
                            sigset_t worker_signals, saved_signals;
                            /* A replacement inherits supervisor dispositions.
                             * Block those signals across fork until the child
                             * has restored the worker handlers. */
                            sigemptyset(&worker_signals);
                            sigaddset(&worker_signals, SIGHUP);
                            sigaddset(&worker_signals, SIGTERM);
                            sigaddset(&worker_signals, SIGINT);
                            sigaddset(&worker_signals, SIGCHLD);
                            sigaddset(&worker_signals, SIGUSR1);
                            sigaddset(&worker_signals, SIGUSR2);
                            sigaddset(&worker_signals, SIGALRM);
                            sigaddset(&worker_signals, SIGWINCH);
                            if (sigprocmask(SIG_BLOCK, &worker_signals,
                                            &saved_signals) < 0) {
                                syslog(LOG_CRIT, "could not block worker signals - %m");
                                shutting_down = 1;
                                break;
                            }
                            child = fork();
                            if (child == 0) {
                                worker_slot = i;
                                if (metrics_fd >= 0) { (void)close(metrics_fd); metrics_fd = -1; }
                                thttpd_set_title("thttpd: worker [privsep:%u]", (unsigned)port);
                                free(children);
                                signal(SIGTERM, handle_term);
                                signal(SIGINT, handle_term);
                                signal(SIGCHLD, handle_chld);
                                signal(SIGHUP, handle_hup);
                                signal(SIGALRM, handle_alrm);
                                signal(SIGUSR1, handle_usr1);
                                signal(SIGUSR2, handle_usr2);
                                signal(SIGWINCH, SIG_DFL);
                                httpd_set_structured_logs(structured_access_logs);
                                /* The supervisor may hold an old logfile fd
                                 * after rotation. Reopen in the worker loop. */
                                got_hup = 1;
                                if (sigprocmask(SIG_SETMASK, &saved_signals, NULL) < 0)
                                    _exit(1);
                                (void) alarm(OCCASIONAL_TIME * 3);
                                if (fdwatch_after_fork() < 0) _exit(1);
                                goto worker_event_loop;
                            }
                            if (sigprocmask(SIG_SETMASK, &saved_signals, NULL) < 0) {
                                syslog(LOG_CRIT, "could not restore supervisor signals - %m");
                                shutting_down = 1;
                            }
                            if (child > 0) {
                                children[i] = child;
                                ++alive;
                                syslog(LOG_WARNING, "restarted worker slot %d pid %ld", i, (long)child);
                            } else {
                                syslog(LOG_CRIT, "could not restart worker");
                                shutting_down = 1;
                            }
                        }
                    }
                    break;
                }
            }
            if (metrics_fd >= 0)
                admin_metrics_cleanup(metrics_fd, metrics_socket);
            free(children);
            closelog();
            exit(shutting_down && !supervisor_graceful ? 1 : 0);
        }
        /* Workers enter their event loop here; restarted workers join here too. */
worker_event_loop: ;
        /* Child continues into its own event loop and connection table. */
    }

    if (worker_count == 1)
        thttpd_set_title("thttpd: worker [privsep:%u]", (unsigned)port);

#ifdef __linux__
    if (worker_count >= 4)
        mmc_enable_medium_sendfile();
#endif

    /* Initialize our connections table. */
    connects = NEW( connecttab, max_connects );
    if (connects == (connecttab*) 0) {
        syslog(LOG_CRIT, "out of memory allocating a connecttab");
        exit(1);
    }
    for (cnum = 0; cnum < max_connects; ++cnum) {
        connects[cnum].conn_state = CNST_FREE;
        connects[cnum].next_free_connect = cnum + 1;
        connects[cnum].hc = (httpd_conn*) 0;
    }
    connects[max_connects - 1].next_free_connect = -1; /* end of link list */
    first_free_connect = 0;
    num_connects = 0;
    httpd_conn_count = 0;

    if (hs != (httpd_server*) 0) {
        if (hs->listen4_fd != -1)
            fdwatch_add_listener_fd(hs->listen4_fd, worker_count >= 4);
        if (hs->listen6_fd != -1)
            fdwatch_add_listener_fd(hs->listen6_fd, worker_count >= 4);
    }

    if (log_rotate_size != 0 && log_rotate_lock_fd >= 0 &&
        tmr_create((struct timeval*)0, rotate_log_timer, JunkClientData,
                   1000L, 1) == (Timer*)0) {
        syslog(LOG_CRIT, "cannot create log rotation timer");
        exit(1);
    }

    /* The parent may now safely replace an old generation. Do this only
     * after listeners and the event-loop descriptor tables exist. */
    generation_worker_ready(generation_ready_fd);
    generation_ready_fd = -1;

    /* Main loop. */
    (void) gettimeofday(&tv, (struct timezone*) 0);
    while ((!terminate) || num_connects > 0) {
        if (got_usr1 && !terminate) {
            terminate = 1;
            if (hs != (httpd_server*) 0) {
                if (hs->listen4_fd != -1)
                    fdwatch_del_fd(hs->listen4_fd);
                if (hs->listen6_fd != -1)
                    fdwatch_del_fd(hs->listen6_fd);
                httpd_unlisten(hs);
            }
        }
        if (terminate && num_connects == 0)
            break;
        if (got_usr2) {
            got_usr2 = 0;
            logstats((struct timeval*) 0);
        }
        /* Do we need to re-open the log file? */
        if (got_hup) {
            int new_access = structured_access_logs;
            int new_stats = structured_stats;
            got_hup = 0;
            if (native_reload_apply(&new_access, &new_stats) < 0) {
                syslog(LOG_ERR, "SIGHUP: rejecting non-live-safe configuration change");
            } else {
                structured_access_logs = new_access;
                structured_stats = new_stats;
                httpd_set_structured_logs(structured_access_logs);
                syslog(LOG_NOTICE, "SIGHUP: applied native log_format/stats_format reload");
            }
            re_open_logfile();
        }
        if ( hs != (httpd_server*) 0 ) {
            if (hs->listen4_fd != -1)
                fdwatch_reset_fd(hs->listen4_fd);
            if (hs->listen6_fd != -1)
                fdwatch_reset_fd(hs->listen6_fd);
        }
        /* Do the fd watch. */
        num_ready = fdwatch(tmr_mstimeout(&tv));
        if (num_ready < 0) {
            if (errno == EINTR || errno == EAGAIN)
                continue; /* try again */
            syslog(LOG_ERR, "fdwatch - %m");
            exit(1);
        }
        (void) gettimeofday(&tv, (struct timezone*) 0);

        if (num_ready == 0) {
            /* No fd's are ready - run the timers. */
            tmr_run(&tv);
            continue;
        }

        /* Accept ready listeners, but also service connections that were
         * already readable or writable in this poll cycle.  Previously a
         * busy listener caused an immediate continue, starving active
         * clients under sustained connection churn. */
        if (hs != (httpd_server*) 0 && hs->listen6_fd != -1
                && fdwatch_check_fd(hs->listen6_fd))
            (void) handle_newconnect(&tv, hs->listen6_fd);
        if (hs != (httpd_server*) 0 && hs->listen4_fd != -1
                && fdwatch_check_fd(hs->listen4_fd))
            (void) handle_newconnect(&tv, hs->listen4_fd);

        /* Find the connections that need servicing. */
        while ((c = (connecttab*) fdwatch_get_next_client_data())
                != (connecttab*) -1) {
            if (c == (connecttab*) 0)
                continue;
            hc = c->hc;
            if (!fdwatch_check_fd(hc->conn_fd))
                /* Something went wrong. */
                clear_connection(c, &tv);
            else
                switch (c->conn_state) {
                case CNST_READING:
                    handle_read(c, &tv);
                    break;
                case CNST_SENDING:
                    handle_send(c, &tv);
                    break;
                case CNST_LINGERING:
                    handle_linger(c, &tv);
                    break;
                }
        }
        tmr_run(&tv);

    }

    /* The main loop terminated. */
    shut_down();
    syslog(LOG_NOTICE, "exiting");
    closelog();
    exit(0);
}

static void parse_args(int argc, char** argv) {
    int argn;

    debug = THTTPD_DEFAULT_DEBUG;
    port = THTTPD_DEFAULT_PORT;
    dir = THTTPD_DEFAULT_DIR;
    data_dir = THTTPD_DEFAULT_DIR;
#ifdef ALWAYS_CHROOT
    do_chroot = 1;
#else /* ALWAYS_CHROOT */
    do_chroot = 0;
#endif /* ALWAYS_CHROOT */
    no_log = 0;
    no_symlink_check = do_chroot;
#ifdef ALWAYS_VHOST
    do_vhost = 1;
#else /* ALWAYS_VHOST */
    do_vhost = 0;
#endif /* ALWAYS_VHOST */
#ifdef ALWAYS_GLOBAL_PASSWD
    do_global_passwd = 1;
#else /* ALWAYS_GLOBAL_PASSWD */
    do_global_passwd = 0;
#endif /* ALWAYS_GLOBAL_PASSWD */
#ifdef CGI_PATTERN
    cgi_pattern = CGI_PATTERN;
#else /* CGI_PATTERN */
    cgi_pattern = (char*) 0;
#endif /* CGI_PATTERN */
#ifdef CGI_LIMIT
    cgi_limit = CGI_LIMIT;
#else /* CGI_LIMIT */
    cgi_limit = 0;
#endif /* CGI_LIMIT */
    url_pattern = (char*) 0;
    no_empty_referrers = 0;
    local_pattern = (char*) 0;
    throttlefile = (char*) 0;
    hostname = (char*) 0;
    logfile = (char*) 0;
    pidfile = (char*) 0;
    worker_count = 1;
    fdwatch_set_capacity(8192);
    user = THTTPD_DEFAULT_USER;
    charset = DEFAULT_CHARSET;
    p3p = "";
    max_age = -1;
    do_chroot = THTTPD_DEFAULT_CHROOT;
    no_symlink_check = do_chroot;
    do_vhost = THTTPD_DEFAULT_VHOST;
    cgi_pattern = THTTPD_DEFAULT_CGI_PATTERN;
    cgi_limit = THTTPD_DEFAULT_CGI_LIMIT;
    /* Diagnose CLI mistakes before trying to load a missing config.
     * Skip option values in this preflight (a hostname could be "-?").
     * CLI options still override config values in the second pass. */
    {
        int i;
        const char *explicit_config = (const char*) 0;
        for (i = 1; i < argc; ++i) {
            const char *arg = argv[i];
            if (strcmp(arg, "--help") == 0 || strcmp(arg, "-?") == 0) {
                cli_print_help(stdout);
                exit(0);
            }
            if (strcmp(arg, "-V") == 0) {
                printf("%s\n", SERVER_SOFTWARE);
                exit(0);
            }
            if (cli_has_value(arg)) {
                if (i + 1 >= argc)
                    cli_error("missing value for option", arg);
                if (strcmp(arg, "-C") == 0) explicit_config = argv[i + 1];
                ++i;
            } else if (!cli_is_switch(arg)) {
                cli_error(arg[0] == '-' ? "unknown option" :
                          "unexpected argument", arg);
            }
        }
        if (explicit_config) read_config((char*)explicit_config);
        else load_default_config();
    }
    argn = 1;
    while (argn < argc && argv[argn][0] == '-') {
        if (strcmp(argv[argn], "--check-config") == 0) {
            check_config_only = 1;
        } else if (strcmp(argv[argn], "-V") == 0) {
            (void) printf("%s\n", SERVER_SOFTWARE);
            exit(0);
        } else if (strcmp(argv[argn], "-C") == 0 && argn + 1 < argc) {
            ++argn;
            /* Configuration already loaded before command-line overrides. */
        } else if (strcmp(argv[argn], "-W") == 0 && argn + 1 < argc) {
            char *end; long n;
            ++argn; errno = 0; n = strtol(argv[argn], &end, 10);
            if (errno || !*argv[argn] || *end || n < 1 || n > 64) {
                fprintf(stderr, "invalid workers: %s (1..64)\n", argv[argn]); exit(1);
            }
            worker_count = (int)n;
        } else if (strcmp(argv[argn], "-p") == 0 && argn + 1 < argc) {
            ++argn;
            {
                char *end; unsigned long n;
                errno = 0; n = strtoul(argv[argn], &end, 10);
                if (errno || !*argv[argn] || *end || n < 1 || n > 65535) {
                    fprintf(stderr, "invalid port: %s\n", argv[argn]); exit(1);
                }
                port = (unsigned short)n; port_explicitly_set = 1;
            }
        } else if (strcmp(argv[argn], "-A") == 0 && argn + 1 < argc) {
            ++argn;
            if (strcasecmp(argv[argn], "ipv4") == 0) listen_protocol = 4;
            else if (strcasecmp(argv[argn], "ipv6") == 0) listen_protocol = 6;
            else if (strcasecmp(argv[argn], "both") == 0) listen_protocol = 46;
            else { fprintf(stderr, "invalid protocol: %s (use ipv4, ipv6 or both)\n", argv[argn]); exit(1); }
        } else if (strcmp(argv[argn], "-d") == 0 && argn + 1 < argc) {
            ++argn;
            dir = argv[argn];
        } else if (strcmp(argv[argn], "-r") == 0) {
            do_chroot = 1;
            no_symlink_check = 1;
        } else if (strcmp(argv[argn], "-nor") == 0) {
            do_chroot = 0;
            no_symlink_check = 0;
        } else if (strcmp(argv[argn], "-dd") == 0 && argn + 1 < argc) {
            ++argn;
            data_dir = argv[argn];
        } else if (strcmp(argv[argn], "-s") == 0)
            no_symlink_check = 0;
        else if (strcmp(argv[argn], "-nos") == 0)
            no_symlink_check = 1;
        else if (strcmp(argv[argn], "-u") == 0 && argn + 1 < argc) {
            ++argn;
            user = argv[argn];
        } else if (strcmp(argv[argn], "-c") == 0 && argn + 1 < argc) {
            ++argn;
            cgi_pattern = argv[argn];
        } else if (strcmp(argv[argn], "-t") == 0 && argn + 1 < argc) {
            ++argn;
            throttlefile = argv[argn];
        } else if (strcmp(argv[argn], "-h") == 0 && argn + 1 < argc) {
            ++argn;
            hostname = argv[argn];
        } else if (strcmp(argv[argn], "-l") == 0 && argn + 1 < argc) {
            ++argn;
            logfile = argv[argn];
        } else if (strcmp(argv[argn], "-v") == 0)
            do_vhost = 1;
        else if (strcmp(argv[argn], "-nov") == 0)
            do_vhost = 0;
        else if (strcmp(argv[argn], "-g") == 0)
            do_global_passwd = 1;
        else if (strcmp(argv[argn], "-nog") == 0)
            do_global_passwd = 0;
        else if (strcmp(argv[argn], "-i") == 0 && argn + 1 < argc) {
            ++argn;
            pidfile = argv[argn];
        } else if (strcmp(argv[argn], "-T") == 0 && argn + 1 < argc) {
            ++argn;
            charset = argv[argn];
        } else if (strcmp(argv[argn], "-P") == 0 && argn + 1 < argc) {
            ++argn;
            p3p = argv[argn];
        } else if (strcmp(argv[argn], "-M") == 0 && argn + 1 < argc) {
            ++argn;
            max_age = atoi(argv[argn]);
        } else if (strcmp(argv[argn], "-D") == 0)
            debug = 1;
        else
            cli_error("unknown option", argv[argn]);
        ++argn;
    }
    if (argn != argc)
        cli_error("unexpected argument", argv[argn]);
    validate_config();
}

static void validate_config(void) {
    if (static_only_vhost_count && !do_vhost) {
        fprintf(stderr, "vhost_static_only requires vhost=1; refusing unenforced policy\n");
        exit(1);
    }
    if (check_config_only) {
        if (!do_chroot)
            fprintf(stderr, "WARNING: chroot=0; use an unprivileged service account and restrict filesystem access.\n");
        if (no_symlink_check && !do_chroot)
            fprintf(stderr, "WARNING: symlink checks are disabled without chroot confinement.\n");
        if (user && strcmp(user, "root") == 0)
            fprintf(stderr, "WARNING: user=root is unsafe; configure a non-root account before starting.\n");
        if (log_rotate_size && (!logfile || !*logfile))
            fprintf(stderr, "WARNING: log rotation is configured without logfile; rotation will not run.\n");
    }
    if (!port_explicitly_set || !listen_protocol) {
        fprintf(stderr, "port and protocol must both be specified (-p PORT -A ipv4|ipv6|both, or in -C config)\n");
        exit(1);
    }
#ifndef USE_IPV6
    if (listen_protocol != 4) {
        fprintf(stderr, "IPv6 requested but this build has no USE_IPV6 support\n");
        exit(1);
    }
#endif
}

/* Keep help independent of the config file and of daemon process startup. */
static int cli_color_enabled(FILE *out)
{
    const char *term = getenv("TERM");
    const char *disabled = getenv("NO_COLOR");
    return isatty(fileno(out)) &&
           (!disabled || !*disabled) &&
           term && *term && strcmp(term, "dumb") != 0;
}

static void cli_heading(FILE *out, const char *title, int color)
{
    fprintf(out, "\n%s%s%s\n", color ? "\033[1;32m" : "",
            title, color ? "\033[0m" : "");
}

static void cli_print_help(FILE *out)
{
    int color = cli_color_enabled(out);
    fprintf(out, "%s%s%s\n",
            color ? "\033[1;32m" : "", SERVER_SOFTWARE,
            color ? "\033[0m" : "");
    fputs("Lightweight, secure HTTP server\n", out);

    cli_heading(out, "USAGE", color);
    fputs("  thttpd [options]\n"
          "  thttpd -s reload\n", out);

    cli_heading(out, "GENERAL", color);
    fputs("  --help, -?            Show this help and exit\n"
          "  -V                    Show version and exit\n"
          "  --check-config        Validate configuration and exit\n"
          "  -C <file>             Load configuration file\n"
          "  -D                    Run in foreground (no daemonise)\n", out);

    cli_heading(out, "SERVER", color);
    fputs("  -p <port>             Listening port (1-65535)\n"
          "  -A <protocol>         ipv4, ipv6 or both\n"
          "  -h <hostname>         Bind hostname/address\n"
          "  -d <directory>        Website document root\n"
          "  -dd <directory>       Data directory\n"
          "  -W <number>           Worker processes (1-64)\n", out);

    cli_heading(out, "SECURITY", color);
    fputs("  -u <user>             Run as specified user\n"
          "  -r / -nor             Enable/disable chroot\n"
          "  -s / -nos             Enable/disable symlink checks\n"
          "  -g / -nog             Enable/disable global password file\n", out);

    cli_heading(out, "FEATURES", color);
    fputs("  -v / -nov             Enable/disable virtual hosting\n"
          "  -c <pattern>          CGI URL pattern\n"
          "  -t <file>             Throttling configuration\n", out);

    cli_heading(out, "LOGGING AND PROCESS", color);
    fputs("  -l <file>             Access log file\n"
          "  -i <file>             PID file\n", out);

    cli_heading(out, "HTTP HEADERS", color);
    fputs("  -T <charset>          Default character encoding\n"
          "  -P <policy>           P3P policy\n"
          "  -M <seconds>          Cache maximum age\n", out);

    cli_heading(out, "DAEMON CONTROL", color);
    fputs("  -s reload             Reload complete daemon configuration\n", out);

    cli_heading(out, "EXAMPLES", color);
    fputs("  thttpd -C /etc/thttpd/thttpd.conf\n"
          "  thttpd -C ./thttpd.conf -D\n"
          "  thttpd --check-config\n"
          "  thttpd -s reload\n", out);

    cli_heading(out, "MORE INFORMATION", color);
    fputs("  Documentation: README.md\n"
          "  Changes:       ChangeLog\n"
          "  Source:        github.com/legion2000SR/thttpd\n", out);
}

static void cli_error(const char *description, const char *argument)
{
    fprintf(stderr, "thttpd: error: %s '%s'\n"
            "Run 'thttpd --help' for available options.\n",
            description, argument);
    exit(1);
}

static int cli_has_value(const char *arg)
{
    static const char *options[] = {
        "-C", "-p", "-A", "-W", "-d", "-dd", "-u", "-c",
        "-t", "-h", "-l", "-i", "-T", "-P", "-M"
    };
    size_t i;
    for (i = 0; i < sizeof(options)/sizeof(options[0]); ++i)
        if (strcmp(arg, options[i]) == 0) return 1;
    return 0;
}

static int cli_is_switch(const char *arg)
{
    static const char *options[] = {
        "-r", "-nor", "-s", "-nos", "-v", "-nov", "-g",
        "-nog", "-D", "--check-config"
    };
    size_t i;
    for (i = 0; i < sizeof(options)/sizeof(options[0]); ++i)
        if (strcmp(arg, options[i]) == 0) return 1;
    return 0;
}

static void load_default_config(void) {
    static const char* paths[] = { "/etc/thttpd/thttpd.conf", "./thttpd.conf" };
    size_t i;
    for (i = 0; i < sizeof(paths)/sizeof(paths[0]); ++i) {
        FILE* fp = fopen(paths[i], "r");
        if (fp) {
            fclose(fp);
            read_config((char*)paths[i]);
            return;
        }
        if (errno != ENOENT) {
            fprintf(stderr, "cannot open configuration %s: %s\n", paths[i], strerror(errno));
            exit(1);
        }
    }
    fprintf(stderr, "ERROR: thttpd.conf not found. Searched /etc/thttpd/thttpd.conf and ./thttpd.conf. Use -C /path/thttpd.conf\n");
    exit(1);
}

static void read_config(char* filename) {
    FILE* fp;
    char line[10000];
    char* cp;
    char* cp2;
    char* name;
    char* value;
    int runtime_rc;
    int chroot_seen = 0;
    int explicit_vhost = -1;
    unsigned long config_line = 0;

    loaded_config = filename;
    fp = fopen(filename, "r");
    if (fp == (FILE*) 0) {
        perror(filename);
        exit(1);
    }

    while (fgets(line, sizeof(line), fp) != (char*) 0) {
        ++config_line;
        if (strchr(line, '\n') == NULL && !feof(fp)) {
            int remaining;
            /* A truncated directive must never become a valid setting. */
            remaining = fgetc(fp);
            if (remaining != EOF) {
                fprintf(stderr, "%s:%lu: configuration line exceeds %lu bytes\n",
                        filename, config_line, (unsigned long)(sizeof(line) - 1));
                fclose(fp);
                exit(1);
            }
        }
        /* One key=value per line; whitespace around either side is allowed.
         * Legacy bare flags such as "nochroot" remain accepted. */
        if ((cp = strchr(line, '#')) != (char*) 0) *cp = '\0';
        cp = line + strspn(line, " \t\n\r");
        if (*cp == '\0') continue;
        cp2 = cp + strlen(cp);
        while (cp2 > cp && strchr(" \t\n\r", cp2[-1])) *--cp2 = '\0';
        name = cp;
        value = strchr(name, '=');
        if (value != (char*) 0) {
            char *name_end;
            *value++ = '\0';
            name_end = name + strlen(name);
            while (name_end > name && strchr(" \t", name_end[-1])) *--name_end = '\0';
            value += strspn(value, " \t");
            cp2 = value + strlen(value);
            while (cp2 > value && strchr(" \t", cp2[-1])) *--cp2 = '\0';
        }
        {
            /* Interpret. */
            if ((runtime_rc = runtime_setting(name, value)) != 0) {
                if (runtime_rc < 0) { fprintf(stderr, "%s:%lu: invalid runtime setting: %s\n", filename, config_line, name); exit(1); }
            } else if (strncmp(name, "tls_", 4) == 0) {
                /* TLS frontend settings in the same configuration file. */
                value_required(name, value);
            } else if (strcasecmp(name, "debug") == 0) {
                no_value_required(name, value);
                debug = 1;
            } else if (strcasecmp(name, "fd_capacity") == 0) {
                char *end; long n;
                value_required(name, value);
                errno = 0; n = strtol(value, &end, 10);
                if (errno || !*value || *end || n < 64 || n > 1048576) {
                    fprintf(stderr, "invalid fd_capacity: %s (64..1048576)\n", value); exit(1);
                }
                fdwatch_set_capacity((int)n);
            } else if (strcasecmp(name, "keepalive") == 0) {
                value_required(name, value);
                if (strcmp(value, "0") == 0) keepalive_enabled = 0;
                else if (strcmp(value, "1") == 0) keepalive_enabled = 1;
                else { fprintf(stderr, "invalid keepalive: %s (0|1)\n", value); exit(1); }
            } else if (strcasecmp(name, "keepalive_timeout") == 0 ||
                       strcasecmp(name, "keepalive_max_requests") == 0) {
                char* end;
                unsigned long n;
                value_required(name, value);
                errno = 0;
                n = strtoul(value, &end, 10);
                if (errno || !*value || *end || n < 1 ||
                    (strcasecmp(name, "keepalive_timeout") == 0 && n > 120) ||
                    (strcasecmp(name, "keepalive_max_requests") == 0 && n > 1000)) {
                    fprintf(stderr, "invalid %s: %s (timeout 1..120, requests 1..1000)\n", name, value);
                    exit(1);
                }
                if (strcasecmp(name, "keepalive_timeout") == 0)
                    keepalive_timeout = (unsigned int)n;
                else keepalive_max_requests = (unsigned int)n;
            } else if (strcasecmp(name, "workers") == 0) {
                char *end; long n;
                value_required(name, value);
                errno = 0; n = strtol(value, &end, 10);
                if (errno || !*value || *end || n < 1 || n > 64) {
                    fprintf(stderr, "invalid workers: %s (1..64)\n", value); exit(1);
                }
                worker_count = (int)n;
            } else if (strcasecmp(name, "port") == 0) {
                value_required(name, value);
                {
                    char *endptr; unsigned long n;
                    errno = 0; n = strtoul(value, &endptr, 10);
                    if (errno || !*value || *endptr || n == 0 || n > 65535) {
                        fprintf(stderr, "invalid port: %s\n", value); exit(1);
                    }
                    port = (unsigned short)n; port_explicitly_set = 1;
                }
            } else if (strcasecmp(name, "protocol") == 0) {
                value_required(name, value);
                if (strcasecmp(value, "ipv4") == 0) listen_protocol = 4;
                else if (strcasecmp(value, "ipv6") == 0) listen_protocol = 6;
                else if (strcasecmp(value, "both") == 0) listen_protocol = 46;
                else { fprintf(stderr, "invalid protocol: %s (use ipv4, ipv6 or both)\n", value); exit(1); }
            } else if (strcasecmp(name, "dir") == 0) {
                value_required(name, value);
                dir = e_strdup(value);
            } else if (strcasecmp(name, "chroot") == 0) {
                if (++chroot_seen > 1) { fprintf(stderr, "%s: ERROR: duplicate chroot setting in %s; keep exactly one chroot=0 or chroot=1\n", argv0, filename); exit(1); }
                /* Accept both legacy bare 'chroot' and explicit chroot=0/1. */
                if (value == (char*) 0 || !*value || strcasecmp(value, "1") == 0 ||
                    strcasecmp(value, "yes") == 0 || strcasecmp(value, "true") == 0 ||
                    strcasecmp(value, "on") == 0) do_chroot = 1;
                else if (strcasecmp(value, "0") == 0 || strcasecmp(value, "no") == 0 ||
                         strcasecmp(value, "false") == 0 || strcasecmp(value, "off") == 0)
                    do_chroot = 0;
                else { fprintf(stderr, "invalid chroot: %s (use 0 or 1)\n", value); exit(1); }
                no_symlink_check = do_chroot;
            } else if (strcasecmp(name, "nochroot") == 0) {
                if (++chroot_seen > 1) { fprintf(stderr, "%s: ERROR: conflicting chroot/nochroot settings in %s\n", argv0, filename); exit(1); }
                no_value_required(name, value);
                do_chroot = 0;
                no_symlink_check = 0;
            } else if (strcasecmp(name, "data_dir") == 0) {
                value_required(name, value);
                data_dir = e_strdup(value);
            } else if (strcasecmp(name, "nosymlinkcheck") == 0) {
                no_value_required(name, value);
                no_symlink_check = 1;
            } else if (strcasecmp(name, "symlinkcheck") == 0) {
                no_value_required(name, value);
                no_symlink_check = 0;
            } else if (strcasecmp(name, "user") == 0) {
                value_required(name, value);
                user = e_strdup(value);
            } else if (strcasecmp(name, "cgipat") == 0) {
                value_required(name, value);
                cgi_pattern = e_strdup(value);
            } else if (strcasecmp(name, "cgilimit") == 0) {
                value_required(name, value);
                {
                    char* end;
                    long n;
                    errno = 0;
                    n = strtol(value, &end, 10);
                    if (errno || end == value || *end || n < 0 || n > 100000) {
                        fprintf(stderr, "%s:%lu: invalid cgilimit '%s' (0..100000)\n",
                                filename, config_line, value);
                        exit(1);
                    }
                    cgi_limit = (int)n;
                }
            } else if (strcasecmp(name, "cgi_max_upload_mb") == 0) {
                unsigned long long parsed;
                char* end;
                value_required(name, value);
                if (*value == '-' || *value == '+') {
                    fprintf(stderr, "invalid cgi_max_upload_mb: %s\n", value);
                    exit(1);
                }
                errno = 0;
                parsed = strtoull(value, &end, 10);
                if (errno == ERANGE || end == value || *end != '\0' ||
                    parsed == 0 || parsed > (size_t)-1 / (1024U * 1024U)) {
                    fprintf(stderr, "invalid cgi_max_upload_mb: %s\n", value);
                    exit(1);
                }
                cgi_max_upload_bytes = (size_t) parsed * (1024U * 1024U);
            } else if (strcasecmp(name, "urlpat") == 0) {
                value_required(name, value);
                url_pattern = e_strdup(value);
            } else if (strcasecmp(name, "noemptyreferers") == 0
                    || strcasecmp(name, "noemptyreferrers") == 0) {
                no_value_required(name, value);
                no_empty_referrers = 1;
            } else if (strcasecmp(name, "localpat") == 0) {
                value_required(name, value);
                local_pattern = e_strdup(value);
            } else if (strcasecmp(name, "throttles") == 0) {
                value_required(name, value);
                throttlefile = e_strdup(value);
            } else if (strcasecmp(name, "host") == 0) {
                value_required(name, value);
                hostname = e_strdup(value);
            } else if (strcasecmp(name, "reuse_port") == 0) {
                value_required(name, value);
                if (strcmp(value, "0") == 0) reuse_port_enabled = 0;
                else if (strcmp(value, "1") == 0) reuse_port_enabled = 1;
                else {
                    fprintf(stderr, "%s:%lu: reuse_port must be 0 or 1\n",
                            filename, config_line);
                    exit(1);
                }
            } else if (strcasecmp(name, "metrics_socket") == 0) {
                value_required(name, value);
                if (value[0] != '/' || strlen(value) >= 108) {
                    fprintf(stderr, "%s:%lu: metrics_socket must be an absolute Unix socket path shorter than 108 bytes\n",
                            filename, config_line);
                    exit(1);
                }
                metrics_socket = e_strdup(value);
            } else if (strcasecmp(name, "stats_format") == 0) {
                value_required(name, value);
                if (strcasecmp(value, "text") == 0) structured_stats = 0;
                else if (strcasecmp(value, "json") == 0) structured_stats = 1;
                else {
                    fprintf(stderr, "%s:%lu: invalid stats_format '%s' (text|json)\n",
                            filename, config_line, value);
                    exit(1);
                }
            } else if (strcasecmp(name, "log_format") == 0) {
                value_required(name, value);
                if (strcasecmp(value, "combined") == 0) structured_access_logs = 0;
                else if (strcasecmp(value, "json") == 0) structured_access_logs = 1;
                else {
                    fprintf(stderr, "%s:%lu: invalid log_format '%s' (combined|json)\n",
                            filename, config_line, value);
                    exit(1);
                }
            } else if (strcasecmp(name, "logfile") == 0) {
                value_required(name, value);
                logfile = e_strdup(value);
            } else if (strcasecmp(name, "log_rotate_size") == 0) {
                char *end;
                unsigned long long mb;
                value_required(name, value);
                errno = 0;
                mb = strtoull(value, &end, 10);
                if (errno || end == value || *end || mb > 1048576ULL) {
                    fprintf(stderr, "invalid log_rotate_size (MiB): %s\n", value);
                    exit(1);
                }
                log_rotate_size = mb * 1024ULL * 1024ULL;
            } else if (strcasecmp(name, "log_rotate_keep") == 0) {
                char *end;
                long count;
                value_required(name, value);
                errno = 0;
                count = strtol(value, &end, 10);
                if (errno || end == value || *end || count < 1 || count > 100) {
                    fprintf(stderr, "invalid log_rotate_keep: %s\n", value);
                    exit(1);
                }
                log_rotate_keep = (int)count;
            } else if (strcasecmp(name, "error_pages") == 0) {
                value_required(name, value);
                if (strcmp(value, "1") == 0) httpd_set_error_pages_enabled(1);
                else if (strcmp(value, "0") == 0) httpd_set_error_pages_enabled(0);
                else { fprintf(stderr, "error_pages must be 0 or 1\n"); exit(1); }
            } else if (strcasecmp(name, "error_directory") == 0) {
                value_required(name, value);
                if (httpd_set_error_directory(value) != 0) {
                    fprintf(stderr, "invalid error_directory\n"); exit(1);
                }
            } else if (strncasecmp(name, "error_page_", 11) == 0) {
                const char* suffix = name + 11;
                int status;
                value_required(name, value);
                if (strlen(suffix) != 3 || strspn(suffix, "0123456789") != 3) {
                    fprintf(stderr, "invalid error_page status\n"); exit(1);
                }
                status = atoi(suffix);
                if (httpd_set_error_page(status, value) != 0) {
                    fprintf(stderr, "invalid custom error page path or status\n"); exit(1);
                }
            } else if (strcasecmp(name, "vhost_static_only") == 0) {
                value_required(name, value);
                if (httpd_add_static_only_vhost(value) != 0) {
                    fprintf(stderr, "%s:%lu: invalid or duplicate vhost_static_only '%s'\n",
                            filename, config_line, value);
                    exit(1);
                }
                ++static_only_vhost_count;
            } else if (strcasecmp(name, "vhost_map") == 0) {
                char* separator;
                value_required(name, value);
                separator = strchr(value, ':');
                if (!separator || separator == value || !separator[1]) {
                    fprintf(stderr, "vhost_map expects hostname:directory\n");
                    exit(1);
                }
                *separator = '\0';
                if (httpd_add_named_vhost(value, separator + 1) != 0) {
                    fprintf(stderr, "invalid or duplicate vhost_map: %s\n", value);
                    exit(1);
                }
                if (explicit_vhost < 0) do_vhost = 1;
            } else if (strcasecmp(name, "vhost_default") == 0) {
                value_required(name, value);
                if (httpd_set_vhost_default(value) != 0) {
                    fprintf(stderr, "invalid or duplicate vhost_default\n");
                    exit(1);
                }
                if (explicit_vhost < 0) do_vhost = 1;
            } else if (strcasecmp(name, "vhost") == 0) {
                /* Accept vhost=0/1 while retaining the legacy bare switch. */
                if (!value) explicit_vhost = 1;
                else if (strcmp(value, "1") == 0) explicit_vhost = 1;
                else if (strcmp(value, "0") == 0) explicit_vhost = 0;
                else {
                    fprintf(stderr, "%s: vhost must be 0 or 1\n", argv0);
                    exit(1);
                }
            } else if (strcasecmp(name, "novhost") == 0) {
                no_value_required(name, value);
                explicit_vhost = 0;
            } else if (strcasecmp(name, "globalpasswd") == 0) {
                no_value_required(name, value);
                do_global_passwd = 1;
            } else if (strcasecmp(name, "noglobalpasswd") == 0) {
                no_value_required(name, value);
                do_global_passwd = 0;
            } else if (strcasecmp(name, "pidfile") == 0) {
                value_required(name, value);
                pidfile = e_strdup(value);
            } else if (strcasecmp(name, "charset") == 0) {
                value_required(name, value);
                charset = e_strdup(value);
            } else if (strcasecmp(name, "p3p") == 0) {
                value_required(name, value);
                p3p = e_strdup(value);
            } else if (strcasecmp(name, "max_age") == 0) {
                value_required(name, value);
                {
                    char* end;
                    long n;
                    errno = 0;
                    n = strtol(value, &end, 10);
                    if (errno || end == value || *end || n < 0 || n > 31536000) {
                        fprintf(stderr, "%s:%lu: invalid max_age '%s' (0..31536000 seconds)\n",
                                filename, config_line, value);
                        exit(1);
                    }
                    max_age = (int)n;
                }
            } else {
                (void) fprintf(stderr, "%s:%lu: unknown config option '%s'\n",
                        filename, config_line, name);
                exit(1);
            }

        }

    }

    if (explicit_vhost >= 0) do_vhost = explicit_vhost;
    (void) fclose(fp);
}

static void value_required(char* name, char* value) {
    if (value == (char*) 0) {
        (void) fprintf(stderr, "%s: value required for %s option\n", argv0,
                name);
        exit(1);
    }
}

static void no_value_required(char* name, char* value) {
    if (value != (char*) 0) {
        (void) fprintf(stderr, "%s: no value required for %s option\n", argv0,
                name);
        exit(1);
    }
}

static char*
e_strdup(char* oldstr) {
    char* newstr;

    newstr = strdup(oldstr);
    if (newstr == (char*) 0) {
        syslog(LOG_CRIT, "out of memory copying a string");
        (void) fprintf(stderr, "%s: out of memory copying a string\n", argv0);
        exit(1);
    }
    return newstr;
}

static void lookup_hostname(httpd_sockaddr* sa4P, size_t sa4_len, int* gotv4P,
        httpd_sockaddr* sa6P, size_t sa6_len, int* gotv6P) {
#ifdef USE_IPV6

    struct addrinfo hints;
    char portstr[10];
    int gaierr;
    struct addrinfo* ai;
    struct addrinfo* ai2;
    struct addrinfo* aiv6;
    struct addrinfo* aiv4;
    const char* lookup_host = hostname;
    char* unbracketed_host = (char*) 0;

    /* Accept bracketed IPv6 literals in -h, as used in URLs. */
    if (hostname != (char*) 0 && hostname[0] == '[')
    {
        size_t hostlen = strlen(hostname);
        if (hostlen > 2 && hostname[hostlen - 1] == ']')
        {
            unbracketed_host = (char*) malloc(hostlen - 1);
            if (unbracketed_host == (char*) 0)
            {
                perror("malloc");
                exit(1);
            }
            memcpy(unbracketed_host, hostname + 1, hostlen - 2);
            unbracketed_host[hostlen - 2] = '\0';
            lookup_host = unbracketed_host;
        }
    }

    (void) memset( &hints, 0, sizeof(hints) );
    hints.ai_family = PF_UNSPEC;
    hints.ai_flags = AI_PASSIVE;
    hints.ai_socktype = SOCK_STREAM;
    (void) snprintf( portstr, sizeof(portstr), "%d", (int) port );
    if ( (gaierr = getaddrinfo( lookup_host, portstr, &hints, &ai )) != 0 )
    {
        syslog(
                LOG_CRIT, "getaddrinfo %.80s - %.80s",
                hostname != (char*) 0 ? hostname : "*", gai_strerror( gaierr ) );
        (void) fprintf(
                stderr, "%s: getaddrinfo %s - %s\n",
                argv0, hostname != (char*) 0 ? hostname : "*", gai_strerror( gaierr ) );
        exit( 1 );
    }

    /* Find the first IPv6 and IPv4 entries. */
    aiv6 = (struct addrinfo*) 0;
    aiv4 = (struct addrinfo*) 0;
    for ( ai2 = ai; ai2 != (struct addrinfo*) 0; ai2 = ai2->ai_next )
    {
        switch ( ai2->ai_family )
        {
            case AF_INET6:
            if ( aiv6 == (struct addrinfo*) 0 )
            aiv6 = ai2;
            break;
            case AF_INET:
            if ( aiv4 == (struct addrinfo*) 0 )
            aiv4 = ai2;
            break;
        }
    }

    if ( aiv6 == (struct addrinfo*) 0 )
    *gotv6P = 0;
    else
    {
        if ( sa6_len < aiv6->ai_addrlen )
        {
            syslog(
                    LOG_CRIT, "%.80s - sockaddr too small (%lu < %lu)",
                    hostname != (char*) 0 ? hostname : "*", (unsigned long) sa6_len,
                    (unsigned long) aiv6->ai_addrlen );
            exit( 1 );
        }
        (void) memset( sa6P, 0, sa6_len );
        (void) memmove( sa6P, aiv6->ai_addr, aiv6->ai_addrlen );
        *gotv6P = 1;
    }

    if ( aiv4 == (struct addrinfo*) 0 )
    *gotv4P = 0;
    else
    {
        if ( sa4_len < aiv4->ai_addrlen )
        {
            syslog(
                    LOG_CRIT, "%.80s - sockaddr too small (%lu < %lu)",
                    hostname != (char*) 0 ? hostname : "*", (unsigned long) sa4_len,
                    (unsigned long) aiv4->ai_addrlen );
            exit( 1 );
        }
        (void) memset( sa4P, 0, sa4_len );
        (void) memmove( sa4P, aiv4->ai_addr, aiv4->ai_addrlen );
        *gotv4P = 1;
    }

    freeaddrinfo( ai );
    free(unbracketed_host);

#else /* USE_IPV6 */

    struct hostent* he;

    *gotv6P = 0;

    (void) memset(sa4P, 0, sa4_len);
    sa4P->sa.sa_family = AF_INET;
    if (hostname == (char*) 0)
        sa4P->sa_in.sin_addr.s_addr = htonl(INADDR_ANY);
    else {
        sa4P->sa_in.sin_addr.s_addr = inet_addr(hostname);
        if ((int) sa4P->sa_in.sin_addr.s_addr == -1) {
            he = gethostbyname(hostname);
            if (he == (struct hostent*) 0) {
#ifdef HAVE_HSTRERROR
                syslog(
                        LOG_CRIT, "gethostbyname %.80s - %.80s",
                        hostname, hstrerror( h_errno ) );
                (void) fprintf(
                        stderr, "%s: gethostbyname %s - %s\n",
                        argv0, hostname, hstrerror( h_errno ) );
#else /* HAVE_HSTRERROR */
                syslog(LOG_CRIT, "gethostbyname %.80s failed", hostname);
                (void) fprintf(stderr, "%s: gethostbyname %s failed\n", argv0,
                        hostname);
#endif /* HAVE_HSTRERROR */
                exit(1);
            }
            if (he->h_addrtype != AF_INET) {
                syslog(LOG_CRIT, "%.80s - non-IP network address", hostname);
                (void) fprintf(stderr, "%s: %s - non-IP network address\n",
                        argv0, hostname);
                exit(1);
            }
            (void) memmove(&sa4P->sa_in.sin_addr.s_addr, he->h_addr,
                    he->h_length);
        }
    }
    sa4P->sa_in.sin_port = htons(port);
    *gotv4P = 1;

#endif /* USE_IPV6 */
}

static void read_throttlefile(char* tf) {
    FILE* fp;
    char buf[5000];
    char* cp;
    int len;
    char pattern[5000];
    long max_limit, min_limit;
    struct timeval tv;

    fp = fopen(tf, "r");
    if (fp == (FILE*) 0) {
        syslog(LOG_CRIT, "%.80s - %m", tf);
        perror(tf);
        exit(1);
    }

    (void) gettimeofday(&tv, (struct timezone*) 0);

    while (fgets(buf, sizeof(buf), fp) != (char*) 0) {
        /* Nuke comments. */
        cp = strchr(buf, '#');
        if (cp != (char*) 0)
            *cp = '\0';

        /* Nuke trailing whitespace. */
        len = strlen(buf);
        while (len > 0
                && (buf[len - 1] == ' ' || buf[len - 1] == '\t'
                        || buf[len - 1] == '\n' || buf[len - 1] == '\r'))
            buf[--len] = '\0';

        /* Ignore empty lines. */
        if (len == 0)
            continue;

        /* Parse line. */
        if (sscanf(buf, " %4900[^ \t] %ld-%ld",
                pattern, &min_limit, &max_limit) == 3) {
        } else if (sscanf(buf, " %4900[^ \t] %ld", pattern, &max_limit) == 2)
            min_limit = 0;
        else {
            syslog(LOG_CRIT, "unparsable line in %.80s - %.80s", tf, buf);
            (void) fprintf(stderr, "%s: unparsable line in %.80s - %.80s\n",
                    argv0, tf, buf);
            continue;
        }

        /* Nuke any leading slashes in pattern. */
        if (pattern[0] == '/')
            (void) memmove(pattern, pattern + 1, strlen(pattern + 1) + 1);
        while ((cp = strstr(pattern, "|/")) != (char*) 0)
            (void) memmove(cp + 1, cp + 2, strlen(cp + 2) + 1);

        /* Check for room in throttles. */
        if (numthrottles >= maxthrottles) {
            if (maxthrottles == 0) {
                maxthrottles = 100; /* arbitrary */
                throttles = NEW( throttletab, maxthrottles );
            } else {
                maxthrottles *= 2;
                throttles = RENEW( throttles, throttletab, maxthrottles );
            }
            if (throttles == (throttletab*) 0) {
                syslog(LOG_CRIT, "out of memory allocating a throttletab");
                (void) fprintf(stderr,
                        "%s: out of memory allocating a throttletab\n", argv0);
                exit(1);
            }
        }

        /* Add to table. */
        throttles[numthrottles].pattern = e_strdup(pattern);
        throttles[numthrottles].max_limit = max_limit;
        throttles[numthrottles].min_limit = min_limit;
        throttles[numthrottles].rate = 0;
        throttles[numthrottles].bytes_since_avg = 0;
        throttles[numthrottles].num_sending = 0;

        ++numthrottles;
    }
    (void) fclose(fp);
}

static void shut_down(void) {
    int cnum;
    struct timeval tv;

    (void) gettimeofday(&tv, (struct timezone*) 0);
    logstats(&tv);
    for (cnum = 0; cnum < max_connects; ++cnum) {
        if (connects[cnum].conn_state != CNST_FREE)
            httpd_close_conn(connects[cnum].hc, &tv);
        if (connects[cnum].hc != (httpd_conn*) 0) {
            httpd_destroy_conn(connects[cnum].hc);
            free((void*) connects[cnum].hc);
            --httpd_conn_count;
            connects[cnum].hc = (httpd_conn*) 0;
        }
    }
    if (hs != (httpd_server*) 0) {
        httpd_server* ths = hs;
        hs = (httpd_server*) 0;
        if (ths->listen4_fd != -1)
            fdwatch_del_fd(ths->listen4_fd);
        if (ths->listen6_fd != -1)
            fdwatch_del_fd(ths->listen6_fd);
        httpd_terminate(ths);
    }
    mmc_term();
    tmr_term();
    free((void*) connects);
    if (throttles != (throttletab*) 0)
        free((void*) throttles);
}

static int handle_newconnect(struct timeval* tvP, int listen_fd) {
    connecttab* c;
    ClientData client_data;

    /* Accept a moderate batch to drain bursts of new connections without
     * burning a separate epoll wakeup for every small handful of clients.
     * The finite cap still lets readable/writable clients and timers run. */
    enum { MAX_ACCEPT_BATCH = 32 };
    int accepted = 0;
    for (;;) {
        if (accepted >= MAX_ACCEPT_BATCH)
            return 0;
        /* Is there room in the connection table? */
        if (num_connects >= max_connects

            ) {
            /* Out of connection slots.  Run the timers, then the
             ** existing connections, and maybe we'll free up a slot
             ** by the time we get back here.
             */
            syslog(LOG_WARNING, "too many connections!");
            tmr_run(tvP);
            return 0;
        }
        /* Get the first free connection entry off the free list. */
        if (first_free_connect
             == -1|| connects[first_free_connect].conn_state != CNST_FREE) {
            syslog( LOG_CRIT, "the connects free list is messed up" );
            exit( 1 );
        }
        c = &connects[first_free_connect];
        /* Make the httpd_conn if necessary. */
        if (c->hc == (httpd_conn*) 0) {
            c->hc = (httpd_conn*) calloc(1, sizeof(*c->hc));
            if (c->hc == (httpd_conn*) 0) {
                /* Keep the free-list entry available and retry later. */
                syslog(LOG_WARNING, "out of memory allocating an httpd_conn");
                tmr_run(tvP);
                return 0;
            }
            c->hc->initialized = 0;
            ++httpd_conn_count;
        }

        /* Get the connection. */
        switch (httpd_get_conn(hs, listen_fd, c->hc)) {
        /* Some error happened.  Run the timers, then the
         ** existing connections.  Maybe the error will clear.
         */
        case GC_FAIL:
            tmr_run(tvP);
            return 0;

            /* No more connections to accept for now. */
        case GC_NO_MORE:
            return 1;
        }
#if DDOS_ENABLED
        if (ddos_reject(c->hc, tvP->tv_sec)) {
            syslog(LOG_NOTICE, "DDoS: rejecting client %.64s", httpd_ntoa(&c->hc->client_addr));
            close(c->hc->conn_fd);
            c->hc->conn_fd = -1;
            continue;
        }
#endif
        ++accepted;
        c->conn_state = CNST_READING;
        /* Pop it off the free list. */
        first_free_connect = c->next_free_connect;
        c->next_free_connect = -1;
        ++num_connects;
        client_data.p = c;
        c->active_at = tvP->tv_sec;
        c->wakeup_timer = (Timer*) 0;
        c->linger_timer = (Timer*) 0;
        c->next_byte_index = 0;
        c->numtnums = 0;
        c->tcp_corked = 0;
        c->requests_served = 0;
        c->completed_bytes = 0;
        c->started_at = tvP->tv_sec;

        /* accept4() already set O_NONBLOCK atomically on Linux. */
        if (!c->hc->accepted_nonblocking)
            httpd_set_ndelay(c->hc->conn_fd);

        fdwatch_add_fd(c->hc->conn_fd, c, FDW_READ);

        ++stats_connections;
        admin_metrics_accepted(worker_slot);
        if (num_connects > stats_simultaneous)
            stats_simultaneous = num_connects;

#if defined(__linux__)
        /* When exactly one nonblocking socket is active, the request may
         * already be waiting in the receive queue. Try parsing it now to
         * save another epoll wakeup. EAGAIN is harmless: the fd is already
         * registered for level-triggered readability. Cap speculation at
         * one socket per accept batch to preserve fairness under load.
         * Account for the connection before reading because a complete
         * response may synchronously close and release its connection. */
        if (accepted == 1 && num_connects == 1 &&
            c->hc->accepted_nonblocking)
            handle_read(c, tvP);
#endif
    }
}

static void handle_read(connecttab* c, struct timeval* tvP) {
    int sz;
    ClientData client_data;
    httpd_conn* hc = c->hc;

    /* Bound incomplete request headers even when DDoS filtering is disabled.
     * Do not allocate or read beyond the configured header ceiling. */
    const size_t header_limit =
#if DDOS_ENABLED
        DDOS_MAX_HEADER_BYTES;
#else
        5000;
#endif
    size_t available;

    if (hc->read_idx >= header_limit) {
        httpd_send_err(hc, 400, httpd_err400title, "", httpd_err400form, "");
        finish_connection(c, tvP);
        return;
    }
    if (hc->read_idx >= hc->read_size) {
        /* Most requests have small headers.  Avoid allocating a full page
         * per connection while preserving the existing header size limit. */
        size_t target = hc->read_size + 4096;
        if (target > header_limit)
            target = header_limit;
        if (httpd_try_realloc_str(&hc->read_buf, &hc->read_size, target) < 0) {
            syslog(LOG_WARNING, "out of memory growing request buffer");
            clear_connection(c, tvP);
            return;
        }
    }

    available = hc->read_size - hc->read_idx;
    if (available > header_limit - hc->read_idx)
        available = header_limit - hc->read_idx;

    /* Read only as many bytes as the header limit permits. */
    sz = read(hc->conn_fd, &(hc->read_buf[hc->read_idx]), available);
    if (sz == 0) {
        /* A client may half-close its write side after its last request.
         * Do not append a spurious 400 after a completed keep-alive reply. */
        if (c->requests_served > 0 && hc->read_idx == 0)
            clear_connection(c, tvP);
        else {
            httpd_send_err(hc, 400, httpd_err400title, "", httpd_err400form, "");
            finish_connection(c, tvP);
        }
        return;
    }
    if (sz < 0) {
        /* Ignore EINTR and EAGAIN.  Also ignore EWOULDBLOCK.  At first glance
         ** you would think that connections returned by fdwatch as readable
         ** should never give an EWOULDBLOCK; however, this apparently can
         ** happen if a packet gets garbled.
         */
        if (errno == EINTR || errno == EAGAIN || errno == EWOULDBLOCK)
            return;
        httpd_send_err(hc, 400, httpd_err400title, "", httpd_err400form, "");
        finish_connection(c, tvP);
        return;
    }
    hc->read_idx += sz;
#if DDOS_ENABLED
    if (cfg_ddos_enabled && hc->read_idx > DDOS_MAX_HEADER_BYTES) {
        httpd_send_err(hc, 400, httpd_err400title, "", httpd_err400form, "");
        finish_connection(c, tvP);
        return;
    }
#endif
    c->active_at = tvP->tv_sec;

    /* Do we have a complete request yet? */
    switch (httpd_got_request(hc)) {
    case GR_NO_REQUEST:
        return;
    case GR_BAD_REQUEST:
        httpd_send_err(hc, 400, httpd_err400title, "", httpd_err400form, "");
        finish_connection(c, tvP);
        return;
    }

    /* Yes.  Try parsing and resolving it. */
    if (httpd_parse_request(hc) < 0) {
        finish_connection(c, tvP);
        return;
    }

    /* The last permitted response must advertise Connection: close.
     * The first request was already counted by ddos_reject() at accept. */
    if (c->requests_served + 1 >= keepalive_max_requests)
        hc->keep_alive = 0;
#if DDOS_ENABLED
    if (c->requests_served != 0 && ddos_reject_reused(hc, tvP->tv_sec)) {
        httpd_send_err(hc, 503, httpd_err503title, "", httpd_err503form, "");
        finish_connection(c, tvP);
        return;
    }
#endif

    /* Check the throttle table */
    if (!check_throttles(c)) {
        httpd_send_err(hc, 503, httpd_err503title, "", httpd_err503form,
                hc->encodedurl);
        finish_connection(c, tvP);
        return;
    }

    /* Start the connection going. */
    if (httpd_start_request(hc, tvP) < 0) {
        /* Something went wrong.  Close down the connection. */
        finish_connection(c, tvP);
        return;
    }

    /* Handled responses (including CGI) may still need low-latency
     * socket writes. Static-file responses choose TCP_NODELAY only after
     * determining whether a verified sendfile can use TCP_CORK. */
    if (hc->file_address == (char*) 0 && !hc->stream_file) {
        int on = 1;
        (void) setsockopt(hc->conn_fd, IPPROTO_TCP, TCP_NODELAY,
                          (char*) &on, sizeof(on));
    }

    /* Fill in end_byte_index. */
    if (hc->got_range) {
        c->next_byte_index = hc->first_byte_index;
        c->end_byte_index = hc->last_byte_index + 1;
    } else if (hc->bytes_to_send < 0)
        c->end_byte_index = 0;
    else
        c->end_byte_index = hc->bytes_to_send;

    /* Check if it's already handled. */
    if (hc->file_address == (char*) 0 && !hc->stream_file) {
        int tind;
        /* HEAD has a complete, length-delimited static response but no
         * file body. Send its headers nonblocking before reusing the fd. */
        if (hc->keep_alive && hc->keepalive_static_response &&
            hc->method == METHOD_HEAD &&
            (hc->status == 200 || hc->status == 206)) {
            c->conn_state = CNST_SENDING;
            c->started_at = tvP->tv_sec;
            c->wouldblock_delay = 0;
            c->next_byte_index = c->end_byte_index = 0;
            if (fdwatch_change_fd(hc->conn_fd, c, FDW_WRITE) < 0)
                clear_connection(c, tvP);
            return;
        }
        /* No file address means someone else is handling it. */
        for (tind = 0; tind < c->numtnums; ++tind)
            throttles[c->tnums[tind]].bytes_since_avg += hc->bytes_sent;
        c->next_byte_index = hc->bytes_sent;
        finish_connection(c, tvP);
        return;
    }
    if (c->next_byte_index >= c->end_byte_index) {
        /* There's nothing to send. */
        finish_connection(c, tvP);
        return;
    }

#ifdef __linux__
    /* A medium-sized file benefits from sendfile only when a prefork
     * worker is busy. At low load, keep the single writev() of headers
     * and mapped body: short-lived connections regressed when every
     * 64 KiB request was forced through a split sendfile response.
     * Large files keep their existing zero-copy policy regardless. */
    {
    int want_sendfile = hc->sb.st_size >= THTTPD_SENDFILE_THRESHOLD ||
        (worker_count >= 4 &&
         hc->sb.st_size >= THTTPD_MEDIUM_SENDFILE_THRESHOLD &&
         num_connects >= 16);
    if (hc->sendfile_fd == -1 && want_sendfile &&
        c->next_byte_index < c->end_byte_index) {
        int fd = mmc_get_cached_fd(hc->file_address, &hc->sb);
        int borrowed = fd >= 0;
        if (!borrowed)
            fd = open(hc->expnfilename, O_RDONLY | O_NONBLOCK | O_CLOEXEC);
        if (fd >= 0) {
            struct stat st;
            if (fstat(fd, &st) == 0 && S_ISREG(st.st_mode) &&
                st.st_dev == hc->sb.st_dev && st.st_ino == hc->sb.st_ino &&
                st.st_size == hc->sb.st_size && st.st_mtime == hc->sb.st_mtime &&
                st.st_ctime == hc->sb.st_ctime) {
                hc->sendfile_fd = fd;
                hc->sendfile_fd_borrowed = borrowed;
            } else {
                if (!borrowed)
                    (void) close(fd);
                hc->sendfile_fd = -2;
            }
        } else
            hc->sendfile_fd = -2;
    }
    } /* medium-file transfer policy */
#endif

    /* Cool, we have a valid connection and a file to send to it. */
    c->conn_state = CNST_SENDING;
    c->started_at = tvP->tv_sec;
    c->wouldblock_delay = 0;
    client_data.p = c;

 #if defined(__linux__) && defined(TCP_CORK)
    /* Linux TCP_CORK takes precedence over an inherited TCP_NODELAY.
     * Do not toggle NODELAY off/on around sendfile: enabling CORK groups
     * headers and the file body even when NODELAY remains set. Leaving the
     * inherited state intact saves two setsockopt calls per large static
     * response, while the existing close/keep-alive paths still uncork.
     * This does not apply to non-Linux sockets or unsent body fallbacks. */
    /* For a full, unthrottled sendfile response, hold the short headers
     * until the first file-body packet. Release the cork on every close
     * path, including errors and lingering-close transitions. */
    if (hc->sendfile_fd >= 0 && !hc->got_range &&
        c->max_limit == THROTTLE_NOLIMIT) {
        int on = 1;
        if (setsockopt(hc->conn_fd, IPPROTO_TCP, TCP_CORK,
                       (char*) &on, sizeof(on)) == 0)
            c->tcp_corked = 1;
    }
#endif
    /* Avoid setting TCP_NODELAY again if the accepted socket inherited it
     * from the listening socket. Otherwise retain the old fallback.
     * Successful TCP_CORK also coalesces headers with large sendfile bodies. */
    if (!hc->accepted_nodelay
#if defined(__linux__) && defined(TCP_CORK)
        && !c->tcp_corked
#endif
       ) {
        int on = 1;
        (void) setsockopt(hc->conn_fd, IPPROTO_TCP, TCP_NODELAY,
                          (char*) &on, sizeof(on));
    }
#ifdef __linux__
    /* Only speculate on the 64 KiB writev fast path when this worker
     * has one active connection. At higher concurrency, spending time on
     * an eager 64 KiB write can delay other ready sockets and accepts.
     * Those requests use the existing fair FDW_WRITE dispatch unchanged.
     * All sendfile response sizes retain their original eager path.
     * A partial write/EAGAIN still falls back to normal writable events. */
    if (c->max_limit == THROTTLE_NOLIMIT &&
        (hc->sendfile_fd >= 0 ||
         (num_connects == 1 && hc->sendfile_fd < 0 &&
          hc->file_address != (char*)0 &&
          c->end_byte_index - c->next_byte_index == (off_t)65536))) {
        handle_send(c, tvP);
        if (hc->sendfile_fd >= 0 && c->conn_state == CNST_SENDING &&
            hc->responselen == 0)
            handle_send(c, tvP);
    }
#endif
    /* Immediate writes may have closed or paused this connection. */
    if (c->conn_state != CNST_SENDING)
        return;
    /* Unfinished responses still need writable readiness notifications. */
    if (fdwatch_change_fd(hc->conn_fd, c, FDW_WRITE) < 0)
        clear_connection(c, tvP);
}

/* Portable bounded fallback for streamed files. No mapping of the file
 * and no per-connection body buffer: partial writes simply re-read at
 * the next unsent offset. EOF before the promised length is an error,
 * so a truncated response can never become a reusable connection. */
static int stream_write(httpd_conn* hc, off_t offset, size_t count) {
    char buf[64 * 1024];
    ssize_t n;
    if (count > sizeof(buf))
        count = sizeof(buf);
    n = pread(hc->sendfile_fd, buf, count, offset);
    if (n == 0 && count != 0) {
        errno = EIO;
        return -1;
    }
    if (n <= 0)
        return (int)n;
    return (int)write(hc->conn_fd, buf, (size_t)n);
}

static void handle_send(connecttab* c, struct timeval* tvP) {
    size_t max_bytes;
    size_t sent_in_batch = 0;
    int send_calls = 0;
    int sz, coast;
    ClientData client_data;
    time_t elapsed;
    httpd_conn* hc = c->hc;
    int tind;

    if (c->max_limit == THROTTLE_NOLIMIT)
        max_bytes = 1000000000L;
    else
        max_bytes = c->max_limit / 4; /* send at most 1/4 seconds worth */

send_more:
    /*
     * Linux can transfer large regular files from page cache to the socket
     * without copying them through userspace.  Keep the mmap path for
     * headers, smaller files and unsupported sendfile destinations.
     * Open only once per connection and verify the file still matches the
     * inode and size that were authorised and mapped for this request.
     */
#ifdef __linux__
    if (hc->responselen == 0 && hc->sendfile_fd >= 0 &&
        !hc->stream_buffered) {
        off_t offset = c->next_byte_index;
        size_t count = MIN(c->end_byte_index - c->next_byte_index, max_bytes);
        /* Bound each syscall so a busy connection cannot monopolise a worker. */
        count = MIN(count, (size_t)1048576 - sent_in_batch);
        sz = (int) sendfile(hc->conn_fd, hc->sendfile_fd, &offset, count);
        if (sz == 0 && count != 0) {
            /* Truncation after open: never loop indefinitely on EOF. */
            clear_connection(c, tvP);
            return;
        }
        if (sz < 0 && (errno == EINVAL || errno == ENOSYS ||
                       errno == EOPNOTSUPP)) {
            if (hc->stream_file) {
                /* Keep the verified descriptor: a streamed response has
                 * no snapshot to fall back to. */
                hc->stream_buffered = 1;
                sz = stream_write(hc, c->next_byte_index, count);
            } else {
                if (!hc->sendfile_fd_borrowed)
                    (void) close(hc->sendfile_fd);
                hc->sendfile_fd = -2;
                hc->sendfile_fd_borrowed = 0;
                sz = write(hc->conn_fd, &(hc->file_address[c->next_byte_index]),
                           MIN(c->end_byte_index - c->next_byte_index, max_bytes));
            }
        }
    } else
#endif
    if (hc->responselen == 0) {
        if (hc->stream_file)
            sz = stream_write(hc, c->next_byte_index,
                              MIN(c->end_byte_index - c->next_byte_index, max_bytes));
        else
            sz = write(hc->conn_fd, &(hc->file_address[c->next_byte_index]),
                       MIN(c->end_byte_index - c->next_byte_index, max_bytes));
    } else {
        if (hc->file_address == (char*) 0) {
            /* Static HEAD or descriptor-streamed body: write headers
             * without pointer arithmetic against a null mapped file. */
            sz = write(hc->conn_fd, hc->response, hc->responselen);
        } else {
#ifdef __linux__
        /* Only split headers from the body when a verified sendfile fd
         * is actually selected. For a medium file intentionally using
         * mmap, preserve the single header+body writev() fast path. */
        if (hc->sendfile_fd >= 0 && c->end_byte_index > c->next_byte_index) {
            sz = write(hc->conn_fd, hc->response, hc->responselen);
        } else
#endif
        {
        struct iovec iv[2];
        iv[0].iov_base = hc->response;
        iv[0].iov_len = hc->responselen;
        iv[1].iov_base = &(hc->file_address[c->next_byte_index]);
        iv[1].iov_len = MIN(c->end_byte_index - c->next_byte_index, max_bytes);
        sz = writev(hc->conn_fd, iv, 2);
        }
        }
    }

    if (sz < 0 && errno == EINTR)
        return;

#ifdef HAVE_EPOLL
    /*
     * EPOLLOUT is level-triggered.  On EAGAIN the kernel will notify us
     * when the socket has room again; removing it from epoll and scheduling
     * a timer only adds latency and timer churn under backpressure.
     * Keep the existing fallback for other event backends and zero writes.
     */
    if (sz < 0 && (errno == EWOULDBLOCK || errno == EAGAIN))
        return;
#endif
    if (sz == 0 || (sz < 0 && (errno == EWOULDBLOCK || errno == EAGAIN))) {
        /* This shouldn't happen, but some kernels, e.g.
         ** SunOS 4.1.x, are broken and select() says that
         ** O_NDELAY sockets are always writable even when
         ** they're actually not.
         **
         ** Current workaround is to block sending on this
         ** socket for a brief adaptively-tuned period.
         ** Fortunately we already have all the necessary
         ** blocking code, for use with throttling.
         */
        c->wouldblock_delay += MIN_WOULDBLOCK_DELAY;
        c->conn_state = CNST_PAUSING;
        fdwatch_del_fd(hc->conn_fd);
        client_data.p = c;
        if (c->wakeup_timer != (Timer*) 0)
            syslog(LOG_ERR, "replacing non-null wakeup_timer!");
        c->wakeup_timer = tmr_create(tvP, wakeup_connection, client_data,
                c->wouldblock_delay, 0);
        if (c->wakeup_timer == (Timer*) 0) {
            syslog(LOG_CRIT, "tmr_create(wakeup_connection) failed");
            exit(1);
        }
        return;
    }

    if (sz < 0) {
        /* Something went wrong, close this connection.
         **
         ** If it's just an EPIPE, don't bother logging, that
         ** just means the client hung up on us.
         **
         ** On some systems, write() occasionally gives an EINVAL.
         ** Dunno why, something to do with the socket going
         ** bad.  Anyway, we don't log those either.
         **
         ** And ECONNRESET isn't interesting either.
         */
        if (errno != EPIPE && errno != EINVAL && errno != ECONNRESET)
            syslog(LOG_ERR, "write - %m sending %.80s", hc->encodedurl);
        clear_connection(c, tvP);
        return;
    }

    /* Ok, we wrote something. */
    c->active_at = tvP->tv_sec;
    /* Was this a headers + file writev()? */
    if (hc->responselen > 0) {
        /* Yes; did we write only part of the headers? */
        if (sz < hc->responselen) {
            /* Yes; move the unwritten part to the front of the buffer. */
            int newlen = hc->responselen - sz;
            (void) memmove(hc->response, &(hc->response[sz]), newlen);
            hc->responselen = newlen;
            sz = 0;
        } else {
            /* Nope, we wrote the full headers, so adjust accordingly. */
            sz -= hc->responselen;
            hc->responselen = 0;
        }
    }
    /* And update how much of the file we wrote. */
    c->next_byte_index += sz;
    c->hc->bytes_sent += sz;
    if (sz > 0)
        sent_in_batch += (size_t) sz;
    for (tind = 0; tind < c->numtnums; ++tind)
        throttles[c->tnums[tind]].bytes_since_avg += sz;

    /* Are we done? */
    if (c->next_byte_index >= c->end_byte_index && hc->responselen == 0) {
        /* Both the entity and its response headers have been sent. */
        finish_connection(c, tvP);
        return;
    }

    /* Tune the (blockheaded) wouldblock delay. */
    if (c->wouldblock_delay > MIN_WOULDBLOCK_DELAY)
        c->wouldblock_delay -= MIN_WOULDBLOCK_DELAY;

    /* If we're throttling, check if we're sending too fast. */
    if (c->max_limit != THROTTLE_NOLIMIT) {
        elapsed = tvP->tv_sec - c->started_at;
        if (elapsed == 0)
            elapsed = 1; /* count at least one second */
        if (c->hc->bytes_sent / elapsed > c->max_limit) {
            c->conn_state = CNST_PAUSING;
            fdwatch_del_fd(hc->conn_fd);
            /* How long should we wait to get back on schedule?  If less
             ** than a second (integer math rounding), use 1/2 second.
             */
            coast = c->hc->bytes_sent / c->max_limit - elapsed;
            client_data.p = c;
            if (c->wakeup_timer != (Timer*) 0)
                syslog(LOG_ERR, "replacing non-null wakeup_timer!");
            c->wakeup_timer = tmr_create(tvP, wakeup_connection, client_data,
                    coast > 0 ? (coast * 1000L) : 500L, 0);
            if (c->wakeup_timer == (Timer*) 0) {
                syslog(LOG_CRIT, "tmr_create(wakeup_connection) failed");
                exit(1);
            }
        }
    }
#ifdef __linux__
    /* One dispatch is limited to four nonblocking sendfile calls / 1 MiB.
     * EAGAIN and EINTR still hand control back to epoll immediately. */
    if (hc->sendfile_fd >= 0 && !hc->stream_buffered && hc->responselen == 0 &&
        c->max_limit == THROTTLE_NOLIMIT &&
        c->conn_state == CNST_SENDING &&
        c->next_byte_index < c->end_byte_index &&
        sent_in_batch < (size_t)1048576 && ++send_calls < 4)
        goto send_more;
#endif
    /* (No check on min_limit here, that only controls connection startups.) */
}

static void handle_linger(connecttab* c, struct timeval* tvP) {
    char buf[4096];
    int r;

    /* In lingering-close mode we just read and ignore bytes.  An error
     ** or EOF ends things, otherwise we go until a timeout.
     */
    r = read(c->hc->conn_fd, buf, sizeof(buf));
    if (r < 0 && (errno == EINTR || errno == EAGAIN))
        return;
    if (r <= 0)
        really_clear_connection(c, tvP);
}

static int check_throttles(connecttab* c) {
    int num;
    long l;

    c->numtnums = 0;
    c->max_limit = c->min_limit = THROTTLE_NOLIMIT;
    for (num = 0; num < numthrottles && c->numtnums < MAXTHROTTLENUMS; ++num)
        if (match(throttles[num].pattern, c->hc->expnfilename)) {
            /* If we're way over the limit, don't even start. */
            if (throttles[num].rate > throttles[num].max_limit * 2)
                return 0;
            /* Also don't start if we're under the minimum. */
            if (throttles[num].rate < throttles[num].min_limit)
                return 0;
            if (throttles[num].num_sending < 0) {
                syslog(LOG_ERR,
                        "throttle sending count was negative"
                        " - shouldn't happen!");
                throttles[num].num_sending = 0;
            }
            c->tnums[c->numtnums++] = num;
            ++throttles[num].num_sending;
            l = throttles[num].max_limit / throttles[num].num_sending;
            if (c->max_limit == THROTTLE_NOLIMIT)
                c->max_limit = l;
            else
                c->max_limit = MIN( c->max_limit, l );
            l = throttles[num].min_limit;
            if (c->min_limit == THROTTLE_NOLIMIT)
                c->min_limit = l;
            else
                c->min_limit = MAX( c->min_limit, l );
        }
    return 1;
}

static void clear_throttles(connecttab* c, struct timeval* tvP) {
    int tind;

    for (tind = 0; tind < c->numtnums; ++tind)
        --throttles[c->tnums[tind]].num_sending;
}

static void update_throttles(ClientData client_data, struct timeval* nowP) {
    int tnum, tind;
    int cnum;
    connecttab* c;
    long l;

    /* Update the average sending rate for each throttle.  This is only used
     ** when new connections start up.
     */
    for (tnum = 0; tnum < numthrottles; ++tnum) {
        throttles[tnum].rate = (2 * throttles[tnum].rate
                + throttles[tnum].bytes_since_avg / THROTTLE_TIME) / 3;
        throttles[tnum].bytes_since_avg = 0;
        /* Log a warning message if necessary. */
        if (throttles[tnum].rate > throttles[tnum].max_limit
                && throttles[tnum].num_sending != 0) {
            if (throttles[tnum].rate > throttles[tnum].max_limit * 2)
                syslog(LOG_NOTICE,
                        "throttle #%d '%.80s' rate %ld"
                        " greatly exceeding limit %ld; %d sending",
                        tnum, throttles[tnum].pattern, throttles[tnum].rate,
                        throttles[tnum].max_limit,
                        throttles[tnum].num_sending);
            else
                syslog(LOG_INFO,
                        "throttle #%d '%.80s' rate %ld"
                        " exceeding limit %ld; %d sending",
                        tnum, throttles[tnum].pattern, throttles[tnum].rate,
                        throttles[tnum].max_limit,
                        throttles[tnum].num_sending);
        }
        if (throttles[tnum].rate < throttles[tnum].min_limit
                && throttles[tnum].num_sending != 0) {
            syslog(LOG_NOTICE,
                    "throttle #%d '%.80s' rate %ld"
                    " lower than minimum %ld; %d sending",
                    tnum, throttles[tnum].pattern, throttles[tnum].rate,
                    throttles[tnum].min_limit,
                    throttles[tnum].num_sending);
        }
    }

    /* Now update the sending rate on all the currently-sending connections,
     ** redistributing it evenly.
     */
    for (cnum = 0; cnum < max_connects; ++cnum) {
        c = &connects[cnum];
        if (c->conn_state == CNST_SENDING || c->conn_state == CNST_PAUSING) {
            c->max_limit = THROTTLE_NOLIMIT;
            for (tind = 0; tind < c->numtnums; ++tind) {
                tnum = c->tnums[tind];
                l = throttles[tnum].max_limit / throttles[tnum].num_sending;
                if (c->max_limit == THROTTLE_NOLIMIT)
                    c->max_limit = l;
                else
                    c->max_limit = MIN( c->max_limit, l );
            }
        }
    }
}

static void finish_connection(connecttab* c, struct timeval* tvP) {
    httpd_conn* hc = c->hc;
    /* Reuse only a fully delivered, length-delimited static response.
     * No CGI, POST, generated errors, or response with pending bytes. */
    if (!terminate && hc->keep_alive && hc->keepalive_static_response &&
        hc->responselen == 0 && c->conn_state == CNST_SENDING &&
        c->next_byte_index >= c->end_byte_index) {
#if defined(__linux__) && defined(TCP_CORK)
        if (c->tcp_corked) {
            int off = 0;
            (void) setsockopt(hc->conn_fd, IPPROTO_TCP, TCP_CORK,
                              (char*) &off, sizeof(off));
            c->tcp_corked = 0;
        }
#endif
        c->completed_bytes += hc->bytes_sent;
        clear_throttles(c, tvP);
        httpd_finish_request(hc, tvP);
        httpd_reset_request(hc);
        c->requests_served++;
        c->numtnums = 0;
        c->next_byte_index = 0;
        c->end_byte_index = 0;
        c->started_at = tvP->tv_sec;
        c->active_at = tvP->tv_sec;
        c->conn_state = CNST_READING;
        /* Keep the socket in the same epoll table: no accept/reconnect. */
        if (fdwatch_change_fd(hc->conn_fd, c, FDW_READ) < 0)
            clear_connection(c, tvP);
        return;
    }

    /* Existing close and error paths must still flush any buffered reply. */
    httpd_write_response(hc);
    clear_connection(c, tvP);
}

static void clear_connection(connecttab* c, struct timeval* tvP) {
    ClientData client_data;

#if defined(__linux__) && defined(TCP_CORK)
    /* Uncork before shutdown or close, even if sendfile failed. */
    if (c->tcp_corked) {
        int off = 0;
        (void) setsockopt(c->hc->conn_fd, IPPROTO_TCP, TCP_CORK,
                          (char*) &off, sizeof(off));
        c->tcp_corked = 0;
    }
#endif
    if (c->wakeup_timer != (Timer*) 0) {
        tmr_cancel(c->wakeup_timer);
        c->wakeup_timer = 0;
    }

    /* This is our version of Apache's lingering_close() routine, which is
     ** their version of the often-broken SO_LINGER socket option.  For why
     ** this is necessary, see http://www.apache.org/docs/misc/fin_wait_2.html
     ** What we do is delay the actual closing for a few seconds, while reading
     ** any bytes that come over the connection.  However, we don't want to do
     ** this unless it's necessary, because it ties up a connection slot and
     ** file descriptor which means our maximum connection-handling rate
     ** is lower.  So, elsewhere we set a flag when we detect the few
     ** circumstances that make a lingering close necessary.  If the flag
     ** isn't set we do the real close now.
     */
    if (c->conn_state == CNST_LINGERING) {
        /* If we were already lingering, shut down for real. */
        tmr_cancel(c->linger_timer);
        c->linger_timer = (Timer*) 0;
        c->hc->should_linger = 0;
    }
    if (c->hc->should_linger) {
        if (c->conn_state != CNST_PAUSING)
            fdwatch_del_fd(c->hc->conn_fd);
        c->conn_state = CNST_LINGERING;
        shutdown(c->hc->conn_fd, SHUT_WR);
        fdwatch_add_fd(c->hc->conn_fd, c, FDW_READ);
        client_data.p = c;
        if (c->linger_timer != (Timer*) 0)
            syslog(LOG_ERR, "replacing non-null linger_timer!");
        c->linger_timer = tmr_create(tvP, linger_clear_connection, client_data,
                LINGER_TIME, 0);
        if (c->linger_timer == (Timer*) 0) {
            syslog(LOG_CRIT, "tmr_create(linger_clear_connection) failed");
            exit(1);
        }
    } else
        really_clear_connection(c, tvP);
}

static void really_clear_connection(connecttab* c, struct timeval* tvP) {
    stats_bytes += c->completed_bytes + c->hc->bytes_sent;
    admin_metrics_completed((long long)(c->completed_bytes + c->hc->bytes_sent), worker_slot);
    if (c->conn_state != CNST_PAUSING) {
        /* Forked CGI children may hold another reference to a client fd.
         * Retain explicit removal if there are active CGI children. */
        if (hs != (httpd_server*) 0 && hs->cgi_count == 0)
            fdwatch_retire_closing_fd(c->hc->conn_fd);
        else
            fdwatch_del_fd(c->hc->conn_fd);
    }
#if DDOS_ENABLED
    ddos_release(c->hc);
#endif
    httpd_close_conn(c->hc, tvP);
    clear_throttles(c, tvP);
    if (c->linger_timer != (Timer*) 0) {
        tmr_cancel(c->linger_timer);
        c->linger_timer = 0;
    }
    c->conn_state = CNST_FREE;
    c->next_free_connect = first_free_connect;
    first_free_connect = c - connects; /* division by sizeof is implied */
    --num_connects;
}

static void idle(ClientData client_data, struct timeval* nowP) {
    int cnum;
    connecttab* c;

    for (cnum = 0; cnum < max_connects; ++cnum) {
        c = &connects[cnum];
        switch (c->conn_state) {
        case CNST_READING:
            if (c->requests_served > 0 && c->hc->read_idx == 0) {
                /* Idle persistent sockets use the configured idle timeout,
                 * not the shorter incomplete-header read timeout. */
                if (nowP->tv_sec - c->active_at >= (time_t)keepalive_timeout)
                    clear_connection(c, nowP);
            } else if (nowP->tv_sec - c->started_at >=
#if DDOS_ENABLED
                DDOS_HEADER_TIMEOUT_SECONDS
#else
                IDLE_READ_TIMELIMIT
#endif
                ) {
                syslog(LOG_INFO, "%.80s connection timed out reading",
                        httpd_ntoa(&c->hc->client_addr));
                httpd_send_err(c->hc, 408, httpd_err408title, "",
                        httpd_err408form, "");
                finish_connection(c, nowP);
            }
            break;
        case CNST_SENDING:
        case CNST_PAUSING:
            if (nowP->tv_sec - c->active_at >= IDLE_SEND_TIMELIMIT) {
                syslog(LOG_INFO, "%.80s connection timed out sending",
                        httpd_ntoa(&c->hc->client_addr));
                clear_connection(c, nowP);
            }
            break;
        }
    }
}

static void wakeup_connection(ClientData client_data, struct timeval* nowP) {
    connecttab* c;

    c = (connecttab*) client_data.p;
    c->wakeup_timer = (Timer*) 0;
    if (c->conn_state == CNST_PAUSING) {
        c->conn_state = CNST_SENDING;
        fdwatch_add_fd(c->hc->conn_fd, c, FDW_WRITE);
    }
}

static void linger_clear_connection(ClientData client_data,
        struct timeval* nowP) {
    connecttab* c;

    c = (connecttab*) client_data.p;
    c->linger_timer = (Timer*) 0;
    really_clear_connection(c, nowP);
}

static void occasional(ClientData client_data, struct timeval* nowP) {
    mmc_cleanup(nowP);
    tmr_cleanup();
    watchdog_flag = 1; /* let the watchdog know that we are alive */
}

#ifdef STATS_TIME
static void show_stats(ClientData client_data, struct timeval* nowP) {
    logstats(nowP);
}
#endif /* STATS_TIME */

/* Generate debugging statistics syslog messages for all packages. */
static void logstats(struct timeval* nowP) {
    struct timeval tv;
    time_t now;
    long up_secs, stats_secs;

    if (nowP == (struct timeval*) 0) {
        (void) gettimeofday(&tv, (struct timezone*) 0);
        nowP = &tv;
    }
    now = nowP->tv_sec;
    up_secs = now - start_time;
    stats_secs = now - stats_time;
    if (stats_secs == 0)
        stats_secs = 1; /* fudge */
    stats_time = now;
    syslog(LOG_NOTICE, "up %ld seconds, stats for %ld seconds:", up_secs,
            stats_secs);

    thttpd_logstats(stats_secs);
    httpd_logstats(stats_secs);
    mmc_logstats(stats_secs);
    fdwatch_logstats(stats_secs);
    tmr_logstats(stats_secs);
}

/* Generate debugging statistics syslog message. */
static void thttpd_logstats(long secs) {
    if (secs > 0) {
        if (structured_stats)
            syslog(LOG_NOTICE,
                    "{\"event\":\"thttpd.stats\",\"pid\":%ld,\"interval_seconds\":%ld,"
                    "\"connections\":%ld,\"connections_per_second\":%.3f,"
                    "\"peak_simultaneous\":%d,\"bytes\":%lld,"
                    "\"bytes_per_second\":%.3f,\"connection_structs\":%d}",
                    (long)getpid(), secs, stats_connections,
                    (double)stats_connections / secs, stats_simultaneous,
                    (long long)stats_bytes, (double)stats_bytes / secs,
                    httpd_conn_count);
        else
            syslog(LOG_NOTICE,
                    "  thttpd - %ld connections (%g/sec), %d max simultaneous,"
                    " %lld bytes (%g/sec), %d httpd_conns allocated",
                    stats_connections, (float) stats_connections / secs,
                    stats_simultaneous, (long long) stats_bytes,
                    (float) stats_bytes / secs, httpd_conn_count);
    }
    stats_connections = 0;
    stats_bytes = 0;
    stats_simultaneous = 0;
}
