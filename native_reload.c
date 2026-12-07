/* Native SIGHUP parser.  Workers remain confined to their chroot and UID.
 * Keep a read-only handle to the original configuration DIRECTORY across the
 * chroot boundary: openat() sees atomically replaced config files, while the
 * pathname remains fixed and O_NOFOLLOW rejects substituted symlinks.
 *
 * Only log_format and stats_format are mutable.  Every other directive is
 * checked against the original snapshot, and is rejected if changed.
 * Do not expand this whitelist for privileges, paths or listener settings.
 */
#ifndef _GNU_SOURCE
#define _GNU_SOURCE 1
#endif
#include "native_reload.h"
#include <ctype.h>
#include <errno.h>
#include <fcntl.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <sys/types.h>
#include <unistd.h>

#define RELOAD_MAX_BYTES (1024U * 1024U)
#define RELOAD_LINE_BYTES 10000

static int reload_dirfd = -1;
static char *reload_basename;
static char *baseline_immutable;
static size_t baseline_length;

struct reload_snapshot {
    char *immutable;
    size_t length, capacity;
    int access_json, stats_json;
    int seen_access, seen_stats;
};

static char *trim(char *s)
{
    char *end;
    while (isspace((unsigned char)*s)) ++s;
    end = s + strlen(s);
    while (end > s && isspace((unsigned char)end[-1])) --end;
    *end = '\0';
    return s;
}

static int append_line(struct reload_snapshot *item, const char *line)
{
    size_t n = strlen(line) + 1, next;
    char *p;
    if (n > RELOAD_MAX_BYTES - item->length) return -1;
    next = item->length + n;
    if (next > item->capacity) {
        size_t new_cap = item->capacity ? item->capacity * 2 : 4096;
        if (new_cap < next) new_cap = next;
        if (new_cap > RELOAD_MAX_BYTES) new_cap = RELOAD_MAX_BYTES;
        p = realloc(item->immutable, new_cap);
        if (!p) return -1;
        item->immutable = p;
        item->capacity = new_cap;
    }
    memcpy(item->immutable + item->length, line, n);
    item->length = next;
    return 0;
}

static int read_snapshot(struct reload_snapshot *snapshot)
{
    struct stat st;
    char line[RELOAD_LINE_BYTES], normalized[RELOAD_LINE_BYTES];
    int fd;
    FILE *fp;
    size_t total = 0;
    if (reload_dirfd < 0 || !reload_basename) return -1;
    fd = openat(reload_dirfd, reload_basename,
                O_RDONLY | O_CLOEXEC | O_NOFOLLOW | O_NONBLOCK);
    if (fd < 0) return -1;
    if (fstat(fd, &st) || !S_ISREG(st.st_mode) ||
        (st.st_mode & 0022) || st.st_size > RELOAD_MAX_BYTES) {
        close(fd);
        errno = EPERM;
        return -1;
    }
    fp = fdopen(fd, "r");
    if (!fp) { close(fd); return -1; }
    while (fgets(line, sizeof(line), fp)) {
        char *key, *value, *eq, *comment;
        size_t size = strlen(line);
        total += size;
        if (total > RELOAD_MAX_BYTES ||
            (size && line[size-1] != '\n' && !feof(fp))) goto invalid;
        comment = strchr(line, '#');
        if (comment) *comment = '\0';
        key = trim(line);
        if (!*key) continue;
        eq = strchr(key, '=');
        if (!eq) {
            /* A legacy bare switch is immutable, so preserve it verbatim. */
            if (append_line(snapshot, key)) goto invalid;
            continue;
        }
        *eq = '\0';
        value = trim(eq + 1);
        key = trim(key);
        if (!*key) goto invalid;
        if (strcasecmp(key, "log_format") == 0) {
            if (snapshot->seen_access++) goto invalid;
            if (strcasecmp(value, "json") == 0) snapshot->access_json = 1;
            else if (strcasecmp(value, "combined") == 0)
                snapshot->access_json = 0;
            else goto invalid;
        } else if (strcasecmp(key, "stats_format") == 0) {
            if (snapshot->seen_stats++) goto invalid;
            if (strcasecmp(value, "json") == 0) snapshot->stats_json = 1;
            else if (strcasecmp(value, "text") == 0)
                snapshot->stats_json = 0;
            else goto invalid;
        } else {
            int n = snprintf(normalized, sizeof(normalized), "%s=%s", key, value);
            if (n < 0 || (size_t)n >= sizeof(normalized) ||
                append_line(snapshot, normalized)) goto invalid;
        }
    }
    if (ferror(fp)) goto invalid;
    fclose(fp);
    return 0;
invalid:
    fclose(fp);
    errno = EINVAL;
    return -1;
}

int native_reload_init(const char *config_path)
{
    char *absolute, *slash, *base;
    struct reload_snapshot initial = { 0 };
    if (!config_path || !*config_path) return 0;
    absolute = realpath(config_path, NULL);
    if (!absolute) return -1;
    slash = strrchr(absolute, '/');
    if (!slash || !slash[1]) { free(absolute); errno = EINVAL; return -1; }
    base = strdup(slash + 1);
    if (!base) { free(absolute); return -1; }
    if (slash == absolute) slash[1] = '\0';
    else *slash = '\0';
    reload_dirfd = open(absolute, O_PATH | O_DIRECTORY | O_CLOEXEC);
    free(absolute);
    if (reload_dirfd < 0) { free(base); return -1; }
    reload_basename = base;
    if (read_snapshot(&initial)) {
        free(initial.immutable);
        native_reload_close();
        return -1;
    }
    baseline_immutable = initial.immutable;
    baseline_length = initial.length;
    return 0;
}

int native_reload_apply(int *json_access, int *json_stats)
{
    struct reload_snapshot proposed = { 0 };
    int result;
    if (reload_dirfd < 0 || !json_access || !json_stats)
        return 0;
    result = read_snapshot(&proposed);
    if (result == 0 &&
        (proposed.length != baseline_length ||
         (baseline_length &&
          memcmp(baseline_immutable, proposed.immutable, baseline_length) != 0))) {
        errno = EPERM;
        result = -1;
    }
    if (result == 0) {
        *json_access = proposed.access_json;
        *json_stats = proposed.stats_json;
        result = 1;
    }
    free(proposed.immutable);
    return result;
}

void native_reload_close(void)
{
    if (reload_dirfd >= 0) close(reload_dirfd);
    reload_dirfd = -1;
    free(reload_basename);
    reload_basename = NULL;
    free(baseline_immutable);
    baseline_immutable = NULL;
    baseline_length = 0;
}
