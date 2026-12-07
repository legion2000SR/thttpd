/* Runtime settings, shared by thttpd and its CGI children. */
#ifndef THTTPD_RUNTIME_SETTINGS_H
#define THTTPD_RUNTIME_SETTINGS_H
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <errno.h>
#include <limits.h>
#include <ctype.h>
#define DDOS_TRACKED_IPS 1024 /* fixed storage capacity */
#define DDOS_ENABLED 1 /* compile support, runtime toggle below */
#define PHP_ENABLED 1 /* compile support, runtime toggle below */
#define LOCAL_CGI_HARDENING 1 /* compile support, runtime toggle below */
extern int cfg_ddos_enabled;
extern int cfg_ddos_max_connections_per_ip;
extern int cfg_ddos_max_requests_per_minute;
extern int cfg_ddos_max_total_connections;
extern int cfg_ddos_header_timeout_seconds;
extern int cfg_ddos_tls_handshake_timeout_seconds;
extern int cfg_ddos_max_header_bytes;
extern int cfg_ddos_temporary_block_seconds;
extern int cfg_local_cgi_hardening;
extern int cfg_local_cgi_cpu_seconds;
extern unsigned long cfg_local_cgi_address_space_bytes;
extern unsigned long cfg_local_cgi_file_size_bytes;
extern int cfg_local_cgi_open_files;
extern int cfg_xff_enabled;
extern const char *cfg_xff_trusted_proxies;
extern int cfg_php_enabled;
extern const char * cfg_php_fpm_socket;
extern int cfg_php_max_request_seconds;
extern unsigned long cfg_php_max_request_body_bytes;
extern int cfg_wordpress_rewrite;
extern const char *cfg_php_fpm_document_root;
#define DDOS_MAX_CONNECTIONS_PER_IP cfg_ddos_max_connections_per_ip
#define DDOS_MAX_REQUESTS_PER_MINUTE cfg_ddos_max_requests_per_minute
#define DDOS_MAX_TOTAL_CONNECTIONS cfg_ddos_max_total_connections
#define DDOS_HEADER_TIMEOUT_SECONDS cfg_ddos_header_timeout_seconds
#define DDOS_TLS_HANDSHAKE_TIMEOUT_SECONDS cfg_ddos_tls_handshake_timeout_seconds
#define DDOS_MAX_HEADER_BYTES cfg_ddos_max_header_bytes
#define DDOS_TEMPORARY_BLOCK_SECONDS cfg_ddos_temporary_block_seconds
#define LOCAL_CGI_CPU_SECONDS cfg_local_cgi_cpu_seconds
#define LOCAL_CGI_ADDRESS_SPACE_BYTES cfg_local_cgi_address_space_bytes
#define LOCAL_CGI_FILE_SIZE_BYTES cfg_local_cgi_file_size_bytes
#define LOCAL_CGI_OPEN_FILES cfg_local_cgi_open_files
#define PHP_FPM_SOCKET cfg_php_fpm_socket
#define PHP_MAX_REQUEST_SECONDS cfg_php_max_request_seconds
#define PHP_MAX_REQUEST_BODY_BYTES cfg_php_max_request_body_bytes
#define PHP_FPM_DOCUMENT_ROOT cfg_php_fpm_document_root
#ifdef THTTPD_SETTINGS_DEFINE
int cfg_ddos_enabled = 1;
int cfg_ddos_max_connections_per_ip = 20;
int cfg_ddos_max_requests_per_minute = 60;
int cfg_ddos_max_total_connections = 512;
int cfg_ddos_header_timeout_seconds = 10;
int cfg_ddos_tls_handshake_timeout_seconds = 5;
int cfg_ddos_max_header_bytes = 16384;
int cfg_ddos_temporary_block_seconds = 60;
int cfg_local_cgi_hardening = 0;
int cfg_local_cgi_cpu_seconds = 20;
unsigned long cfg_local_cgi_address_space_bytes = 268435456UL;
unsigned long cfg_local_cgi_file_size_bytes = 16777216UL;
int cfg_local_cgi_open_files = 64;
int cfg_xff_enabled = 0;
const char *cfg_xff_trusted_proxies = "";
int cfg_php_enabled = 1;
const char * cfg_php_fpm_socket = "/run/php/php-fpm.sock";
int cfg_php_max_request_seconds = 30;
unsigned long cfg_php_max_request_body_bytes = 16777216UL;
int cfg_wordpress_rewrite = 0;
const char *cfg_php_fpm_document_root = "";
/* Unknown settings are left to the legacy daemon parser; this parser handles
 * only shared security/PHP settings and rejects invalid values. */
static int runtime_setting(const char *key, const char *value) {
    char *end; unsigned long long n;
    if (!value) return 0; /* legacy bare daemon switches */
    errno = 0; n = strtoull(value, &end, 10);
    if (!strcmp(key, "ddos_enabled")) { if (errno || !end || *end || n > 1) return -1; cfg_ddos_enabled = (int)n; return 1; }
    if (!strcmp(key, "ddos_max_connections_per_ip")) { if (errno || !end || *end || n > 2147483647ULL) return -1; cfg_ddos_max_connections_per_ip = (int)n; return 1; }
    if (!strcmp(key, "ddos_max_requests_per_minute")) { if (errno || !end || *end || n > 2147483647ULL) return -1; cfg_ddos_max_requests_per_minute = (int)n; return 1; }
    if (!strcmp(key, "ddos_max_total_connections")) { if (errno || !end || *end || n > 2147483647ULL) return -1; cfg_ddos_max_total_connections = (int)n; return 1; }
    if (!strcmp(key, "ddos_header_timeout_seconds")) { if (errno || !end || *end || n > 2147483647ULL) return -1; cfg_ddos_header_timeout_seconds = (int)n; return 1; }
    if (!strcmp(key, "ddos_tls_handshake_timeout_seconds")) { if (errno || !end || *end || n > 2147483647ULL) return -1; cfg_ddos_tls_handshake_timeout_seconds = (int)n; return 1; }
    if (!strcmp(key, "ddos_max_header_bytes")) { if (errno || !end || *end || n > 2147483647ULL) return -1; cfg_ddos_max_header_bytes = (int)n; return 1; }
    if (!strcmp(key, "ddos_temporary_block_seconds")) { if (errno || !end || *end || n > 2147483647ULL) return -1; cfg_ddos_temporary_block_seconds = (int)n; return 1; }
    if (!strcmp(key, "local_cgi_hardening")) { if (errno || !end || *end || n > 1) return -1; cfg_local_cgi_hardening = (int)n; return 1; }
    if (!strcmp(key, "local_cgi_cpu_seconds")) { if (errno || !end || *end || n > 2147483647ULL) return -1; cfg_local_cgi_cpu_seconds = (int)n; return 1; }
    if (!strcmp(key, "local_cgi_address_space_bytes")) { if (errno || !end || *end || n > ULONG_MAX) return -1; cfg_local_cgi_address_space_bytes = (unsigned long)n; return 1; }
    if (!strcmp(key, "local_cgi_file_size_bytes")) { if (errno || !end || *end || n > ULONG_MAX) return -1; cfg_local_cgi_file_size_bytes = (unsigned long)n; return 1; }
    if (!strcmp(key, "local_cgi_open_files")) { if (errno || !end || *end || n > 2147483647ULL) return -1; cfg_local_cgi_open_files = (int)n; return 1; }
    if (!strcmp(key, "proxy_x_forwarded_for")) { if (errno || !end || *end || n > 1) return -1; cfg_xff_enabled = (int)n; return 1; }
    if (!strcmp(key, "proxy_trusted_proxies")) { if (strlen(value) > 4096) return -1; cfg_xff_trusted_proxies = strdup(value); return cfg_xff_trusted_proxies ? 1 : -1; }
    if (!strcmp(key, "php_enabled")) { if (errno || !end || *end || n > 1) return -1; cfg_php_enabled = (int)n; return 1; }
    if (!strcmp(key, "php_fpm_socket")) { if (strlen(value) >= 108) return -1; cfg_php_fpm_socket = strdup(value); return cfg_php_fpm_socket ? 1 : -1; }
    if (!strcmp(key, "php_max_request_seconds")) { if (errno || !end || *end || n > 2147483647ULL) return -1; cfg_php_max_request_seconds = (int)n; return 1; }
    if (!strcmp(key, "php_max_request_body_bytes")) { if (errno || !end || *end || n > ULONG_MAX) return -1; cfg_php_max_request_body_bytes = (unsigned long)n; return 1; }
    if (!strcmp(key, "wordpress_rewrite")) { if (errno || !end || *end || n > 1) return -1; cfg_wordpress_rewrite = (int)n; return 1; }
    if (!strcmp(key, "php_fpm_document_root")) {
        /* External FPM sees the original filesystem, not the HTTP chroot. */
        size_t i, len = strlen(value);
        if (len < 2 || len >= 4096 || value[0] != '/' || value[len - 1] == '/') return -1;
        for (i = 1; i < len; ++i) {
            if ((unsigned char)value[i] < 0x20 || (unsigned char)value[i] == 0x7f) return -1;
            if (value[i] == '/' && value[i-1] == '/') return -1;
            if (value[i] == '.' && (i == 1 || value[i - 1] == '/') &&
                (value[i+1] == '/' || value[i+1] == '\0' ||
                 (value[i+1] == '.' && (value[i+2] == '/' || value[i+2] == '\0')))) return -1;
        }
        cfg_php_fpm_document_root = strdup(value);
        return cfg_php_fpm_document_root ? 1 : -1;
    }
    return 0;
}
#endif
#endif
