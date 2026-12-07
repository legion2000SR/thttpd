/* Optional PHP-FPM FastCGI/1.0 client, used only in the CGI subprocess.
 * No PHP source is served statically if this handler fails.
 */
#ifndef THTTPD_PHP_FASTCGI_H
#define THTTPD_PHP_FASTCGI_H
#include <sys/socket.h>
#include <sys/un.h>
#include <sys/time.h>
#include <limits.h>
#include <sys/stat.h>

/* Stream sockets may complete only part of a record in one call. */
static int fcgi_write_all(int fd, const void *buf, size_t n) {
    const unsigned char *p = (const unsigned char *)buf;
    while (n) {
        ssize_t r = write(fd, p, n);
        if (r < 0 && errno == EINTR) continue;
        if (r <= 0) return -1;
        p += r; n -= (size_t)r;
    }
    return 0;
}
static int fcgi_read_all(int fd, void *buf, size_t n) {
    unsigned char *p = (unsigned char *)buf;
    while (n) {
        ssize_t r = read(fd, p, n);
        if (r < 0 && errno == EINTR) continue;
        if (r <= 0) return -1;
        p += r; n -= (size_t)r;
    }
    return 0;
}
/* FastCGI records have a 16-bit payload length and an eight-byte header. */
static int fcgi_record(int fd, unsigned char type, const void *data, size_t len) {
    unsigned char h[8] = {1, type, 0, 1, 0, 0, 0, 0};
    if (len > 65535) return -1;
    h[4] = (unsigned char)(len >> 8);
    h[5] = (unsigned char)len;
    if (fcgi_write_all(fd, h, sizeof(h)) < 0) return -1;
    return len ? fcgi_write_all(fd, data, len) : 0;
}
/* Parameter lengths use one byte below 128, otherwise four bytes. */
static size_t fcgi_length(unsigned char *p, size_t n) {
    if (n < 128) { p[0] = (unsigned char)n; return 1; }
    p[0] = (unsigned char)((n >> 24) | 0x80);
    p[1] = (unsigned char)(n >> 16);
    p[2] = (unsigned char)(n >> 8);
    p[3] = (unsigned char)n;
    return 4;
}
static int fcgi_param(int fd, const char *name, const char *value) {
    unsigned char p[65535], *q = p;
    size_t nl = strlen(name), vl = strlen(value);
    if (nl + vl + 8 > sizeof(p)) return -1;
    q += fcgi_length(q, nl);
    q += fcgi_length(q, vl);
    memcpy(q, name, nl); q += nl;
    memcpy(q, value, vl); q += vl;
    return fcgi_record(fd, 4, p, (size_t)(q - p));
}
static int php_fpm_bridge(char *const *envp, const char *script, size_t body_len) {
    int fd = -1, result = -1;
    unsigned char *response = NULL;
    size_t response_len = 0, response_cap = 0;
    /* Bound buffered CGI output so backend failures cannot leak partial 200s. */
    const size_t response_max = 8U * 1024U * 1024U;
    struct sockaddr_un addr;
    struct timeval tv;
    unsigned char buf[8192], header[8];
    char path[PATH_MAX], candidate[PATH_MAX], *cwd;
    size_t i, header_end = 0;
    struct stat script_stat;
    unsigned char end_status[8];
    size_t end_used = 0;
    char *const *e;
    size_t remain;
    static const unsigned char begin[8] = {0, 1, 0, 0, 0, 0, 0, 0};
    if (body_len > PHP_MAX_REQUEST_BODY_BYTES) goto done;
    if (!script || !*script || script[0] == '/') goto done;
    /* Preserve relative subdirectories: WordPress uses wp-admin/ and wp-includes/. */
    if (strstr(script, "../") || !strcmp(script, "..") || strstr(script, "/..")) goto done;
    /* Reject control characters in the script name before building CGI params. */
    for (i = 0; script[i]; ++i)
        if ((unsigned char)script[i] < 0x20 || (unsigned char)script[i] == 0x7f) goto done;
    cwd = getcwd(path, sizeof(path));
    if (!cwd || snprintf(candidate, sizeof(candidate), "%s/%s", path, script) >= (int)sizeof(candidate)) goto done;
    /* Do not allow the final script component to be a symlink.  Resolve
     * the containing directory only after the CGI child has chdir'd there. */
    if (lstat(candidate, &script_stat) != 0 ||
        !S_ISREG(script_stat.st_mode) || S_ISLNK(script_stat.st_mode)) goto done;
    if (!realpath(candidate, path) || stat(path, &script_stat) != 0 ||
        !S_ISREG(script_stat.st_mode)) goto done;
    /* PHP-FPM is outside the HTTP chroot. The canonical path above was
     * verified inside the jailed filesystem; map it to the administrator's
     * matching external document root for FastCGI SCRIPT_FILENAME. */
    if (PHP_FPM_DOCUMENT_ROOT[0]) {
        const char *relative = path;
        while (*relative == '/') ++relative;
        if (snprintf(candidate, sizeof(candidate), "%s/%s",
                     PHP_FPM_DOCUMENT_ROOT, relative) >= (int)sizeof(candidate))
            goto done;
        memcpy(path, candidate, strlen(candidate) + 1);
    }
    fd = socket(AF_UNIX, SOCK_STREAM, 0);
    if (fd < 0) goto done;
    tv.tv_sec = PHP_MAX_REQUEST_SECONDS;
    tv.tv_usec = 0;
    if (setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv)) < 0 ||
        setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv)) < 0) goto done;
    memset(&addr, 0, sizeof(addr)); addr.sun_family = AF_UNIX;
    if (strlen(PHP_FPM_SOCKET) >= sizeof(addr.sun_path)) goto done;
    memcpy(addr.sun_path, PHP_FPM_SOCKET, strlen(PHP_FPM_SOCKET) + 1);
    if (connect(fd, (struct sockaddr *)&addr, sizeof(addr)) < 0) { perror("fastcgi connect"); goto done; }
    if (fcgi_record(fd, 1, begin, sizeof(begin)) < 0) goto done;
    if (fcgi_param(fd, "SCRIPT_FILENAME", path) < 0 ||
        fcgi_param(fd, "REDIRECT_STATUS", "200") < 0 ||
        fcgi_param(fd, "GATEWAY_INTERFACE", "CGI/1.1") < 0) goto done;
    for (e = envp; e && *e; ++e) {
        const char *sep = strchr(*e, '=');
        char name[128]; size_t n;
        if (!sep) continue;
        n = (size_t)(sep - *e);
        if (n == 0 || n >= sizeof(name)) goto done;
        memcpy(name, *e, n); name[n] = '\0';
        if (!strcmp(name, "SCRIPT_FILENAME") || !strcmp(name, "REDIRECT_STATUS") ||
            !strcmp(name, "GATEWAY_INTERFACE")) continue;
        if (fcgi_param(fd, name, sep + 1) < 0) goto done;
    }
    if (fcgi_record(fd, 4, NULL, 0) < 0) goto done;
    remain = body_len;
    while (remain) {
        size_t chunk = remain < sizeof(buf) ? remain : sizeof(buf);
        ssize_t r = read(STDIN_FILENO, buf, chunk);
        if (r < 0 && errno == EINTR) continue;
        if (r <= 0 || fcgi_record(fd, 5, buf, (size_t)r) < 0) goto done;
        remain -= (size_t)r;
    }
    if (fcgi_record(fd, 5, NULL, 0) < 0) goto done;
    for (;;) {
        size_t len, pad;
        if (fcgi_read_all(fd, header, sizeof(header)) < 0) goto done;
        if (header[0] != 1 || header[2] != 0 || header[3] != 1 || header[7] != 0) goto done;
        len = ((size_t)header[4] << 8) | header[5]; pad = header[6];
        if (header[1] != 6 && header[1] != 7 && header[1] != 3) goto done;
        if (header[1] == 3 && (len != 8 || pad != 0)) goto done;
        while (len) {
            size_t chunk = len < sizeof(buf) ? len : sizeof(buf);
            if (fcgi_read_all(fd, buf, chunk) < 0) goto done;
            if (header[1] == 3) {
                if (end_used + chunk > sizeof(end_status)) goto done;
                memcpy(end_status + end_used, buf, chunk);
                end_used += chunk;
            }
            if (header[1] == 6 && chunk) {
                size_t required, next_cap;
                unsigned char *next;
                if (chunk > response_max - response_len) goto done;
                required = response_len + chunk;
                if (required > response_cap) {
                    next_cap = response_cap ? response_cap : 8192;
                    while (next_cap < required) {
                        if (next_cap > response_max / 2) { next_cap = response_max; break; }
                        next_cap *= 2;
                    }
                    next = realloc(response, next_cap);
                    if (!next) goto done;
                    response = next;
                    response_cap = next_cap;
                }
                memcpy(response + response_len, buf, chunk);
                response_len += chunk;
            }
            len -= chunk;
        }
        while (pad) {
            size_t chunk = pad < sizeof(buf) ? pad : sizeof(buf);
            if (fcgi_read_all(fd, buf, chunk) < 0) goto done;
            pad -= chunk;
        }
        if (header[1] == 3) {
            /* FastCGI protocol status must indicate request completion. */
            /* Both the FastCGI protocol status and application status must
             * report success before forwarding a buffered response. */
            if (end_used != 8 || end_status[0] || end_status[1] ||
                end_status[2] || end_status[3] || end_status[4] != 0) goto done;
            result = 0; break;
        }
    }
done:
    if (fd >= 0) close(fd);
    if (result == 0) {
        /* The CGI interposer requires a header block.  Never forward a
         * malformed or headerless FastCGI payload as a successful reply. */
        size_t limit = response_len < 16384 ? response_len : 16384;
        for (i = 0; i + 1 < limit; ++i) {
            if (response[i] == '\n' && response[i + 1] == '\n') {
                header_end = i + 2; break;
            }
            if (i + 3 < limit && response[i] == '\r' && response[i+1] == '\n' &&
                response[i+2] == '\r' && response[i+3] == '\n') {
                header_end = i + 4; break;
            }
            if (response[i] == 0) break;
        }
        if (!header_end) result = -1;
        else if (fcgi_write_all(STDOUT_FILENO, response, response_len) < 0) { result = -1; header_end = 1; }
    }
    if (result != 0 && !header_end) {
        const char *msg = "Status: 502 Bad Gateway\r\nContent-Type: text/plain\r\n\r\nPHP-FPM unavailable\n";
        (void)fcgi_write_all(STDOUT_FILENO, msg, strlen(msg));
    }
    free(response);
    return result;
}
#endif
