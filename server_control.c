/* thttpd -s reload: signal the existing supervisor without starting a
 * second daemon. Configured pidfile is discovered from the standard config.
 * Sending SIGHUP is not confirmation that the configuration was accepted.
 */
#ifndef _GNU_SOURCE
#define _GNU_SOURCE 1
#endif
#include "server_control.h"

#include <ctype.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/types.h>
#ifdef __linux__
#include <sys/syscall.h>
#endif
#include <unistd.h>

#ifndef PATH_MAX
#define PATH_MAX 4096
#endif

static char *trim(char *value)
{
    char *end;
    while (isspace((unsigned char)*value)) ++value;
    end = value + strlen(value);
    while (end > value && isspace((unsigned char)end[-1])) --end;
    *end = '\0';
    return value;
}

static int pidfile_from_config(const char *config, char *destination, size_t size)
{
    FILE *fp;
    struct stat st;
    char line[10000];
    int fd, seen = 0;

    fd = open(config, O_RDONLY | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK);
    if (fd < 0) return -1;
    if (fstat(fd, &st) != 0 || !S_ISREG(st.st_mode) ||
        st.st_size > 1048576 || (st.st_mode & 0022)) {
        close(fd);
        errno = EPERM;
        return -1;
    }
    fp = fdopen(fd, "r");
    if (!fp) { close(fd); return -1; }
    while (fgets(line, sizeof(line), fp)) {
        char *name, *value, *equal, *comment;
        size_t n = strlen(line);
        if (n && line[n - 1] != '\n' && !feof(fp)) {
            errno = EINVAL;
            goto fail;
        }
        comment = strchr(line, '#');
        if (comment) *comment = '\0';
        name = trim(line);
        equal = strchr(name, '=');
        if (!equal) continue;
        *equal = '\0';
        value = trim(equal + 1);
        name = trim(name);
        if (strcasecmp(name, "pidfile") != 0) continue;
        if (seen++ || value[0] != '/' || strlen(value) >= size) {
            errno = EINVAL;
            goto fail;
        }
        strcpy(destination, value);
    }
    if (ferror(fp)) goto fail;
    fclose(fp);
    if (!seen) { errno = ENOENT; return -1; }
    return 0;
fail:
    {
        int saved = errno ? errno : EIO;
        fclose(fp);
        errno = saved;
    }
    return -1;
}

static int signal_from_pidfile(const char *path)
{
    struct stat st;
    char data[64], *end;
    long pid;
    ssize_t n;
    int fd, rc;

    fd = open(path, O_RDONLY | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK);
    if (fd < 0) { perror("thttpd: open pidfile"); return 1; }
    if (fstat(fd, &st) != 0 || !S_ISREG(st.st_mode) ||
        (st.st_mode & 0022) || st.st_nlink != 1 ||
        (st.st_uid != geteuid() && st.st_uid != 0)) {
        fprintf(stderr, "thttpd: unsafe pidfile: %s\n", path);
        close(fd);
        return 1;
    }
    n = read(fd, data, sizeof(data) - 1);
    close(fd);
    if (n <= 0 || n > 32) {
        fprintf(stderr, "thttpd: invalid pidfile contents\n");
        return 1;
    }
    data[n] = '\0';
    errno = 0;
    pid = strtol(data, &end, 10);
    while (isspace((unsigned char)*end)) ++end;
    if (errno || pid <= 1 || pid > INT_MAX || *end) {
        fprintf(stderr, "thttpd: invalid server PID\n");
        return 1;
    }
#ifdef __linux__
#if defined(SYS_pidfd_open) && defined(SYS_pidfd_send_signal)
    {
        int pidfd = (int)syscall(SYS_pidfd_open, (pid_t)pid, 0);
        if (pidfd >= 0) {
            rc = (int)syscall(SYS_pidfd_send_signal, pidfd, SIGHUP, NULL, 0);
            {
                int saved = errno;
                close(pidfd);
                errno = saved;
            }
            if (rc < 0) { perror("thttpd: reload"); return 1; }
            printf("thttpd: reload signal sent to PID %ld\n", pid);
            return 0;
        }
        if (errno != ENOSYS && errno != EINVAL) {
            perror("thttpd: pidfd_open");
            return 1;
        }
    }
#endif
#endif
    rc = kill((pid_t)pid, SIGHUP);
    if (rc != 0) { perror("thttpd: reload"); return 1; }
    printf("thttpd: reload signal sent to PID %ld\n", pid);
    return 0;
}

int thttpd_signal_reload(void)
{
    static const char *config_files[] = {
        "/etc/thttpd/thttpd.conf", "./thttpd.conf"
    };
    char pidpath[PATH_MAX];
    const char *config = NULL;
    size_t i;

    for (i = 0; i < sizeof(config_files) / sizeof(config_files[0]); ++i) {
        if (access(config_files[i], F_OK) == 0) {
            config = config_files[i];
            break;
        }
    }
    if (!config) {
        fprintf(stderr, "thttpd: no configuration file found; expected /etc/thttpd/thttpd.conf or ./thttpd.conf\n");
        return 1;
    }
    if (pidfile_from_config(config, pidpath, sizeof(pidpath)) != 0) {
        fprintf(stderr, "thttpd: cannot read an absolute pidfile= from %s: %s\n",
                config, strerror(errno));
        return 1;
    }
    return signal_from_pidfile(pidpath);
}
